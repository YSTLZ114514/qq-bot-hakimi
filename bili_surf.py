#!/usr/bin/env python3
"""Read-only Bilibili ("逛B站") Browsing, Video Parser, Memory & Group Share Engine.

Migrated and streamlined from SurfCore for `qq-bot-hakimi`:
1. Strictly read-only Bilibili access (nav, personalized home feed, popular,
   video detail `/x/web-interface/view`, and own space dynamics). Never likes,
   comments, follows, or reads Bilibili DMs.
2. Reuses existing SurfCore credentials (`~/.dsh/surfcore/bili/credentials.json`)
   and taste preferences (`~/.dsh/surfcore/bili.config.json`) without ever
   printing or logging cookies/tokens.
3. Uses ultra-cheap `gemini-3.5-flash-lite` (~$0.0005/browse) to curate 2-3
   interesting videos per browsing session in the bot's persona and persist
   notes into `data/bili_surf_memory.json`.
4. Parses BV numbers and `b23.tv` short links shared in QQ groups/DMs so the
   bot immediately knows the real video title, UP, stats, and description.
5. Optionally shares top-rated unseen videos to whitelisted QQ groups on a
   configurable daily schedule (default 12:30, 18:30, 21:30).

All Bilibili HTTP traffic uses direct connection (no VPN proxy) for fast domestic
access and zero proxy overhead.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bot_env  # noqa: E402,F401
import gemini_api_client  # noqa: E402
from file_lock import file_lock  # noqa: E402

BILI_MEMORY_PATH = os.path.join(_SCRIPT_DIR, "data", "bili_surf_memory.json")
BILI_LOCK_PATH = os.path.join(_SCRIPT_DIR, "data", "bili_surf.lock")

_SURFCORE_DSH_DIR = os.path.join(os.path.expanduser("~"), ".dsh", "surfcore")
_SURFCORE_BILI_CFG = os.environ.get("BILI_CONFIG_FILE", "").strip() or os.path.join(_SURFCORE_DSH_DIR, "bili.config.json")
_SURFCORE_BILI_CRED = os.environ.get("BILI_CRED_FILE", "").strip() or os.path.join(_SURFCORE_DSH_DIR, "bili", "credentials.json")


def _discover_surfcore_char_file(rel_path: str) -> str:
    """Auto-discover optional legacy SurfCore character file without hardcoding character IDs."""
    chars_dir = os.path.join(_SURFCORE_DSH_DIR, "characters")
    if not os.path.isdir(chars_dir):
        return ""
    try:
        for entry in sorted(os.listdir(chars_dir)):
            cand = os.path.join(chars_dir, entry, rel_path)
            if os.path.isfile(cand):
                return cand
    except OSError:
        pass
    return ""


def _bot_display_name() -> str:
    raw = os.environ.get("BOT_CALL_NAMES", "")
    for part in str(raw).split(","):
        s = part.strip()
        if s:
            return s
    return "哈基米"


_SURFCORE_OLD_MEM = _discover_surfcore_char_file(os.path.join("bili", "bili-memory.json"))
_SURFCORE_WHALE_LOG = _discover_surfcore_char_file(os.path.join("bili", "whale-log.jsonl"))
BILI_DYN_SYNC_PATH = os.path.join(_SCRIPT_DIR, "data", "bili_dynamics_sync.json")
BILI_INBOX_PATH = os.path.join(_SCRIPT_DIR, "data", "bili_inbox_replies.json")
BILI_SENT_LOG_PATH = os.path.join(_SCRIPT_DIR, "data", "bili_sent_comments.json")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Domestic Bilibili APIs bypass local VPN proxy directly
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
B23_RE = re.compile(r"https?://b23\.tv/[0-9A-Za-z]+", re.IGNORECASE)

_VIDEO_CACHE_LOCK = threading.Lock()
_VIDEO_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}
_VIDEO_CACHE_TTL = 600.0

_DEFAULT_LIKES = [
    "AI 工具与插件",
    "鬼畜与怀旧向剪辑",
    "猫咪",
    "Live2D/模型",
    "B站生态八卦",
    "人文历史",
    "网络游戏",
    "科学科普",
    "软件应用",
]
_DEFAULT_DISLIKES = ["带货", "标题党", "纯搬运", "广告推广", "娱乐圈八卦", "键政"]


# ---------------------------------------------------------------------------
# Account & Persistent State Helpers
# ---------------------------------------------------------------------------

def _read_json_file(path: str, default: Any = None) -> Any:
    if not path or not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:
        return default


def load_bili_account() -> Dict[str, Any]:
    """Load read-only Bilibili identity & cookie headers from SurfCore creds (never logged)."""
    cfg = _read_json_file(_SURFCORE_BILI_CFG, {}) or {}
    cred = _read_json_file(_SURFCORE_BILI_CRED, {}) or {}
    self_info = cfg.get("self") if isinstance(cfg.get("self"), dict) else {}
    prefs = cfg.get("preferences") if isinstance(cfg.get("preferences"), dict) else {}

    mid = str(self_info.get("mid") or cred.get("mid") or os.environ.get("BILI_UID", "")).strip()
    name = str(
        self_info.get("name") or cred.get("name") or os.environ.get("BILI_ACCOUNT_NAME", "") or "未配置账号"
    ).strip()

    cookie_parts = []
    if cred.get("sessdata"):
        cookie_parts.append(f"SESSDATA={cred['sessdata']}")
    if cred.get("bili_jct"):
        cookie_parts.append(f"bili_jct={cred['bili_jct']}")
    if cred.get("buvid3"):
        cookie_parts.append(f"buvid3={cred['buvid3']}")
    cookie = "; ".join(cookie_parts)

    headers = {
        "User-Agent": _UA,
        "Referer": f"https://space.bilibili.com/{mid}/dynamic" if mid else "https://www.bilibili.com/",
    }
    if cookie:
        headers["Cookie"] = cookie

    likes = prefs.get("like") if isinstance(prefs.get("like"), list) and prefs.get("like") else _DEFAULT_LIKES
    dislikes = prefs.get("dislike") if isinstance(prefs.get("dislike"), list) and prefs.get("dislike") else _DEFAULT_DISLIKES

    return {
        "mid": mid,
        "name": name,
        "has_credentials": bool(cred.get("sessdata") and cred.get("buvid3")),
        "has_write_credentials": bool(cred.get("sessdata") and cred.get("bili_jct")),
        "csrf": str(cred.get("bili_jct") or "").strip(),
        "headers": headers,
        "likes": [str(x) for x in likes if x],
        "dislikes": [str(x) for x in dislikes if x],
    }


def _import_surfcore_bili_seed() -> List[Dict[str, Any]]:
    """Seed initial watched-video memory once from SurfCore's bili-memory.json if present."""
    raw = _read_json_file(_SURFCORE_OLD_MEM, None)
    if not isinstance(raw, dict):
        return []
    entries = raw.get("entries") or raw.get("items") or []
    if not isinstance(entries, list):
        return []
    seeded: List[Dict[str, Any]] = []
    seen_bv: set[str] = set()
    for it in entries:
        if not isinstance(it, dict):
            continue
        bvid = str(it.get("bvid") or it.get("bv") or "").strip()
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        if bvid and bvid in seen_bv:
            continue
        if bvid:
            seen_bv.add(bvid)
        score = int(it.get("score") or 12)
        note = str(it.get("reason") or it.get("note") or it.get("summary") or "").strip()
        url = str(it.get("url") or (f"https://www.bilibili.com/video/{bvid}/" if bvid else "")).strip()
        seeded.append(
            {
                "id": bvid or str(it.get("id") or f"seed_{len(seeded)}"),
                "bvid": bvid,
                "title": title[:120],
                "owner": str(it.get("owner") or it.get("up") or "").strip(),
                "url": url,
                "score": max(1, min(20, score)),
                "note": note[:220],
                "share_comment": "",
                "kind": str(it.get("kind") or "video"),
                "watched_at": str(it.get("date") or it.get("at") or "")[:19],
                "watched_ts": int(time.time()) - 86400 * 3,
                "shared_at": 0,
            }
        )
    return seeded[:30]


def load_memory() -> Dict[str, Any]:
    data = _read_json_file(BILI_MEMORY_PATH, None)
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data
    seeded = _import_surfcore_bili_seed()
    init = {
        "version": 1,
        "last_browse_ts": 0,
        "last_browse_date": "",
        "browse_count_today": 0,
        "last_share_slots": {},
        "items": seeded,
        "dynamics": [],
    }
    try:
        os.makedirs(os.path.dirname(BILI_MEMORY_PATH), exist_ok=True)
        bot_env.atomic_write_text(BILI_MEMORY_PATH, json.dumps(init, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        pass
    return init


def _save_memory(mem: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(BILI_MEMORY_PATH), exist_ok=True)
    # Keep compact bounded history
    if isinstance(mem.get("items"), list) and len(mem["items"]) > 60:
        mem["items"] = mem["items"][:60]
    if isinstance(mem.get("dynamics"), list) and len(mem["dynamics"]) > 15:
        mem["dynamics"] = mem["dynamics"][:15]
    bot_env.atomic_write_text(BILI_MEMORY_PATH, json.dumps(mem, ensure_ascii=False, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Read-only Bilibili HTTP API Calls
# ---------------------------------------------------------------------------

def _bili_get_json(url: str, headers: Dict[str, str], timeout: float = 8.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def _bili_post_form(
    url: str,
    form_data: Dict[str, Any],
    headers: Dict[str, str],
    referer: str = "",
    timeout: float = 10.0,
) -> Dict[str, Any]:
    post_headers = dict(headers or {})
    post_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    post_headers["Origin"] = "https://www.bilibili.com"
    if referer:
        post_headers["Referer"] = referer
    encoded = urllib.parse.urlencode({k: str(v) for k, v in form_data.items() if v is not None}).encode("utf-8")
    req = urllib.request.Request(url, data=encoded, headers=post_headers, method="POST")
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def resolve_b23_url(short_url: str, timeout: float = 5.0) -> str:
    """Resolve `https://b23.tv/xxxxx` to its canonical Bilibili URL (read-only)."""
    u = str(short_url or "").strip()
    if not B23_RE.match(u):
        return ""
    try:
        req = urllib.request.Request(u, headers={"User-Agent": _UA}, method="GET")
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            return str(resp.geturl() or "")
    except Exception:
        return ""


def extract_bvids_from_text(text: str, resolve_short: bool = True) -> List[str]:
    """Extract unique BV IDs from QQ message text (including `b23.tv` short links)."""
    if not text:
        return []
    found: List[str] = []
    for m in BV_RE.findall(text):
        if m not in found:
            found.append(m)
    if resolve_short and len(found) < 2:
        for short_u in B23_RE.findall(text)[:2]:
            final_u = resolve_b23_url(short_u)
            if final_u:
                for m in BV_RE.findall(final_u):
                    if m not in found:
                        found.append(m)
    return found[:2]


def _fmt_count(n: int) -> str:
    v = int(n or 0)
    if v >= 10000:
        return f"{v / 10000:.1f}万"
    return str(v)


def _fmt_duration(secs: int) -> str:
    s = max(0, int(secs or 0))
    m, r = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m}:{r:02d}"


def fetch_video_info(bvid: str, timeout: float = 6.0) -> Optional[Dict[str, Any]]:
    """Fetch public Bilibili video metadata (cached 10 mins)."""
    bv = str(bvid or "").strip()
    if not BV_RE.fullmatch(bv):
        return None
    now = time.monotonic()
    with _VIDEO_CACHE_LOCK:
        cached = _VIDEO_CACHE.get(bv)
        if cached and now - cached[0] < _VIDEO_CACHE_TTL:
            return dict(cached[1])

    acct = load_bili_account()
    try:
        j = _bili_get_json(
            f"https://api.bilibili.com/x/web-interface/view?bvid={urllib.parse.quote(bv)}",
            acct["headers"],
            timeout=timeout,
        )
        if j.get("code") != 0 or not isinstance(j.get("data"), dict):
            return None
        d = j["data"]
        stat = d.get("stat") if isinstance(d.get("stat"), dict) else {}
        owner = d.get("owner") if isinstance(d.get("owner"), dict) else {}
        info = {
            "bvid": bv,
            "aid": int(d.get("aid") or 0),
            "title": str(d.get("title") or "").strip(),
            "owner": str(owner.get("name") or "").strip(),
            "tname": str(d.get("tname") or "").strip(),
            "desc": re.sub(r"\s+", " ", str(d.get("desc") or "").strip())[:240],
            "duration": _fmt_duration(int(d.get("duration") or 0)),
            "view": _fmt_count(int(stat.get("view") or 0)),
            "danmaku": _fmt_count(int(stat.get("danmaku") or 0)),
            "reply": _fmt_count(int(stat.get("reply") or 0)),
            "like": _fmt_count(int(stat.get("like") or 0)),
            "url": f"https://www.bilibili.com/video/{bv}/",
        }
        with _VIDEO_CACHE_LOCK:
            if len(_VIDEO_CACHE) > 200:
                _VIDEO_CACHE.clear()
            _VIDEO_CACHE[bv] = (now, info)
        return dict(info)
    except Exception:
        return None


def fetch_candidate_videos(limit: int = 12) -> List[Dict[str, Any]]:
    """Fetch fresh candidate videos from personalized home feed + popular list."""
    acct = load_bili_account()
    candidates: List[Dict[str, Any]] = []
    seen: set[str] = set()

    def _add(item: Dict[str, Any], source: str) -> None:
        if not isinstance(item, dict):
            return
        bvid = str(item.get("bvid") or "").strip()
        title = str(item.get("title") or "").strip()
        if not bvid or not title or bvid in seen:
            return
        seen.add(bvid)
        owner = item.get("owner") if isinstance(item.get("owner"), dict) else {}
        stat = item.get("stat") if isinstance(item.get("stat"), dict) else {}
        candidates.append(
            {
                "bvid": bvid,
                "title": title[:100],
                "owner": str(owner.get("name") or "").strip(),
                "tname": str(item.get("tname") or "").strip(),
                "desc": re.sub(r"\s+", " ", str(item.get("desc") or item.get("rcmd_reason", {}).get("content", "") if isinstance(item.get("rcmd_reason"), dict) else item.get("desc") or "")).strip()[:160],
                "duration": _fmt_duration(int(item.get("duration") or 0)),
                "view": _fmt_count(int(stat.get("view") or 0)),
                "source": source,
                "url": f"https://www.bilibili.com/video/{bvid}/",
            }
        )

    # 1. Personalized home feed (uses logged-in account taste!)
    try:
        j = _bili_get_json(
            "https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd?ps=10",
            acct["headers"],
            timeout=8.0,
        )
        if j.get("code") == 0:
            for it in (j.get("data") or {}).get("item") or []:
                _add(it, "首页推荐")
    except Exception:
        pass

    # 2. Bilibili popular list as complement
    try:
        j = _bili_get_json(
            "https://api.bilibili.com/x/web-interface/popular?ps=10&pn=1",
            acct["headers"],
            timeout=8.0,
        )
        if j.get("code") == 0:
            for it in (j.get("data") or {}).get("list") or []:
                _add(it, "热门")
    except Exception:
        pass

    return candidates[:limit]


def fetch_own_dynamics(limit: int = 8) -> List[Dict[str, Any]]:
    """Fetch the bot account's own Bilibili space public dynamics (read-only)."""
    acct = load_bili_account()
    mid = acct.get("mid")
    if not mid or not acct.get("has_credentials"):
        return []
    try:
        j = _bili_get_json(
            f"https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space?host_mid={urllib.parse.quote(mid)}",
            acct["headers"],
            timeout=8.0,
        )
        if j.get("code") != 0:
            return []
        out: List[Dict[str, Any]] = []
        for it in ((j.get("data") or {}).get("items") or [])[:limit]:
            if not isinstance(it, dict):
                continue
            mods = it.get("modules") or {}
            dyn = mods.get("module_dynamic") or {}
            author = mods.get("module_author") or {}
            desc_t = str((dyn.get("desc") or {}).get("text") or "").strip()
            arch = ((dyn.get("major") or {}).get("archive")) or {}
            title = str(arch.get("title") or "").strip()
            bvid = str(arch.get("bvid") or "").strip()
            if not desc_t and not title:
                continue
            out.append(
                {
                    "id": str(it.get("id_str") or it.get("id") or ""),
                    "pub_time": str(author.get("pub_time") or "").strip(),
                    "text": desc_t[:180],
                    "title": title[:100],
                    "bvid": bvid,
                }
            )
        return out
    except Exception:
        return []


# ---------------------------------------------------------------------------
# AI Curation ("逛一趟 B 站" using ultra-cheap gemini-3.5-flash-lite)
# ---------------------------------------------------------------------------

def _record_bili_usage(res: Dict[str, Any], source: str = "bili_surf") -> None:
    try:
        import token_usage
        usage = res.get("usage") or {}
        if res.get("ok") and usage:
            token_usage.record_usage(
                usage,
                session_key="system:bili_surf",
                source=source,
                model=str(res.get("model") or "gemini-3.5-flash-lite"),
                duration_ms=int(res.get("duration_ms") or 0),
                response_len=len(str(res.get("text") or "")),
            )
    except Exception:
        pass


def run_browse_session(max_picks: int = 3) -> Dict[str, Any]:
    """Browse Bilibili feeds, pick 2-3 interesting videos via Flash-Lite, and save notes."""
    acct = load_bili_account()
    candidates = fetch_candidate_videos(limit=14)
    dynamics = fetch_own_dynamics(limit=6)

    with file_lock(BILI_LOCK_PATH):
        mem = load_memory()
        existing_bvs = {str(x.get("bvid") or "") for x in (mem.get("items") or []) if x.get("bvid")}
        fresh = [c for c in candidates if c["bvid"] not in existing_bvs]
        if not fresh:
            if dynamics:
                mem["dynamics"] = dynamics
                _save_memory(mem)
            return {"ok": True, "picked": [], "note": "这次刷到的视频之前都看过了，没发现新货"}

        cand_lines = []
        for idx, c in enumerate(fresh[:10], 1):
            desc_part = f"｜简介:{c['desc'][:70]}" if c.get("desc") else ""
            cand_lines.append(
                f"{idx}. [{c['bvid']}] {c['title']} (UP:{c['owner'] or '未知'}｜分区:{c['tname'] or c['source']}｜播放:{c['view']}｜时长:{c['duration']}{desc_part})"
            )

        prompt = (
            f"你是 {_bot_display_name()}（17岁紫发傲娇哈基米猫娘，B站账号「{acct['name']}」），刚去逛了一趟 B 站。\n"
            f"你的喜好：{'、'.join(acct['likes'][:10])}\n"
            f"你不喜欢/绝对跳过：{'、'.join(acct['dislikes'][:8])}、时政键政、娱乐圈八卦、纯带货广告。\n\n"
            f"这是你刚刷到的候选视频：\n" + "\n".join(cand_lines) + "\n\n"
            f"请从中挑出最合你胃口的 1～{max_picks} 个视频，输出严格 JSON 对象："
            '{"picks":[{"bvid":"BV...","score":15,"note":"20-45字你的观后感（自然短评，不用emoji，绝对禁用中文句号「。」）","share_comment":"30-65字如果要随口分享给QQ群友会说的一两句自然短评（带1个喵，不重复完整标题，不发链接，不用emoji和Markdown，绝对禁用中文句号「。」）"}]}'
            "\n要求：score 为 10～20 的整数（16分以上说明特别有意思）；没有合胃口的就返回 {\"picks\":[]}。"
        )

        res = gemini_api_client.generate_content(
            [{"role": "user", "parts": [{"text": prompt}]}],
            model="gemini-3.5-flash-lite",
            fallback_model="gemini-3.8-flash",
            thought_level="low",
            enable_web_search=False,
            response_mime_type="application/json",
            temperature=0.6,
            timeout=25.0,
        )

        # Record tiny token spend into token_usage ledger if available
        _record_bili_usage(res, source="bili_surf")

        cand_map = {c["bvid"]: c for c in fresh}
        picks_raw: List[Dict[str, Any]] = []
        if res.get("ok") and res.get("text"):
            try:
                parsed = json.loads(gemini_api_client._strip_json_fences(res["text"]))
                if isinstance(parsed, dict) and isinstance(parsed.get("picks"), list):
                    picks_raw = parsed["picks"]
            except Exception:
                picks_raw = []

        now_ts = int(time.time())
        today_key = datetime.datetime.now().strftime("%Y-%m-%d")
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

        added: List[Dict[str, Any]] = []
        for pk in picks_raw[:max_picks]:
            if not isinstance(pk, dict):
                continue
            bv = str(pk.get("bvid") or "").strip()
            src = cand_map.get(bv)
            if not src:
                continue
            score = max(1, min(20, int(pk.get("score") or 13)))
            note = re.sub(r"。+", " ", str(pk.get("note") or "").strip()).strip()[:200]
            share_c = re.sub(r"。+", " ", str(pk.get("share_comment") or note).strip()).strip()[:160]
            entry = {
                "id": bv,
                "bvid": bv,
                "title": src["title"],
                "owner": src["owner"],
                "tname": src.get("tname") or src.get("source") or "",
                "view": src.get("view") or "",
                "duration": src.get("duration") or "",
                "url": src["url"],
                "score": score,
                "note": note,
                "share_comment": share_c,
                "kind": "video",
                "watched_at": now_str,
                "watched_ts": now_ts,
                "shared_at": 0,
            }
            added.append(entry)

        if added:
            mem["items"] = added + [x for x in (mem.get("items") or []) if x.get("bvid") not in {a["bvid"] for a in added}]
        if dynamics:
            mem["dynamics"] = dynamics

        if mem.get("last_browse_date") != today_key:
            mem["last_browse_date"] = today_key
            mem["browse_count_today"] = 1
        else:
            mem["browse_count_today"] = int(mem.get("browse_count_today") or 0) + 1
        mem["last_browse_ts"] = now_ts
        _save_memory(mem)

    return {
        "ok": True,
        "picked": added,
        "candidate_count": len(fresh),
        "dynamics_count": len(dynamics),
    }


def pick_and_share_to_groups(
    napcat_call: Callable[..., Any],
    group_ids: Optional[List[str]] = None,
    min_score: int = 13,
    slot_key: str = "",
) -> Dict[str, Any]:
    """Pick highest-scored unshared recent Bilibili video and share it to whitelisted QQ groups."""
    if group_ids is None:
        raw_wl = os.environ.get("GROUP_WHITELIST_IDS", "")
        group_ids = [x.strip() for x in raw_wl.split(",") if x.strip().isdigit()]
    if not group_ids:
        return {"ok": False, "error": "没有配置白名单群"}

    now = time.time()
    cooldown = 7 * 86400.0

    with file_lock(BILI_LOCK_PATH):
        mem = load_memory()
        items = mem.get("items") or []
        eligible = [
            it
            for it in items
            if isinstance(it, dict)
            and it.get("bvid")
            and int(it.get("score") or 0) >= min_score
            and (now - float(it.get("shared_at") or 0)) > cooldown
        ]
        if not eligible:
            return {"ok": False, "error": "暂无未分享的高分新视频，先发 /逛b站 刷一波吧"}

        # Prefer freshest high-score videos
        eligible.sort(key=lambda x: (-int(x.get("score") or 0), -float(x.get("watched_ts") or 0)))
        chosen = eligible[0]

        comment = str(chosen.get("share_comment") or chosen.get("note") or "刚逛B站刷到这个挺有意思的喵").strip()
        msg = (
            f"【B站摸鱼分享】{chosen['title']}\n"
            f"{chosen['url']}\n"
            f"{comment}"
        )

        sent = 0
        for gid in group_ids:
            try:
                ok, _, _ = napcat_call("/send_group_msg", {"group_id": int(gid), "message": msg}, timeout=6.0)
                if ok:
                    sent += 1
                time.sleep(1.2)
            except Exception:
                pass

        if sent > 0:
            chosen["shared_at"] = int(now)
            if slot_key:
                slots = mem.get("last_share_slots") if isinstance(mem.get("last_share_slots"), dict) else {}
                slots[slot_key] = int(now)
                # Keep last 30 slot entries
                if len(slots) > 30:
                    for old_k in sorted(slots.keys())[:-30]:
                        slots.pop(old_k, None)
                mem["last_share_slots"] = slots
            _save_memory(mem)

        return {"ok": sent > 0, "sent": sent, "video": chosen, "message": msg}


def format_bili_summary_for_admin() -> str:
    acct = load_bili_account()
    mem = load_memory()
    items = mem.get("items") or []
    last_ts = int(mem.get("last_browse_ts") or 0)
    last_str = datetime.datetime.fromtimestamp(last_ts).strftime("%m-%d %H:%M") if last_ts else "尚未逛过"
    lines = [
        f"📺 {_bot_display_name()} 的 B 站摸鱼本（账号：{acct['name']} / UID {acct['mid'] or '未配置'}）",
        f"• 上次逛 B 站：{last_str}｜今日已逛：{int(mem.get('browse_count_today') or 0)} 次｜库内共 {len(items)} 条笔记",
    ]
    if items:
        lines.append("• 最近看过的视频：")
        for it in items[:6]:
            tag = "已分享" if it.get("shared_at") else "待分享"
            lines.append(
                f"  - [{it.get('score', '?')}分/{tag}] {it.get('title', '')[:38]} ({it.get('bvid', '')})\n"
                f"    「{it.get('note', '')[:60]}」"
            )
    lines.append("💡 指令：/逛b站 立刻去刷一趟｜/分享b站 立刻挑条好玩的发到群里")
    return "\n".join(lines)


def build_bili_memory_prompt_section() -> str:
    """Compact Bilibili identity, recent watched videos & posted comments for on-demand prompt injection."""
    acct = load_bili_account()
    mem = load_memory()
    items = mem.get("items") or []
    dyns = mem.get("dynamics") or []
    sent = [x for x in load_sent_comments(limit=12) if x.get("ok")]
    inbox_items = (load_inbox_replies().get("items") or [])[:3]
    lines = [
        "[你的 B 站记忆（真实经历，按需自然聊起，绝不提“插件/记忆库”；若对方问起你在哪评论了或回复了谁，直接如实说出标题、评论内容和直达链接，绝不编造）]",
        f"你的 B 站号叫「{acct['name']}」（UID {acct['mid']}，https://space.bilibili.com/{acct['mid']}），那就是你本人。",
    ]
    if sent:
        lines.append("你最近在 B 站主动发过的评论与回复（带精确楼层链接）：")
        for s in sent[:6]:
            who = f"回复 @{s['target_user']} · " if s.get("target_user") else ""
            lines.append(
                f"- {s.get('at', '')} [{s.get('kind', '评论')}] {who}《{s.get('title', '')[:40]}》："
                f"「{s.get('content', '')[:80]}」｜直达链接：{s.get('url', '')}"
            )
    if items:
        lines.append("最近逛 B 站看过的视频：")
        for it in items[:5]:
            lines.append(
                f"- {it.get('watched_at', '')[:10]} [{it.get('bvid', '')}] {it.get('title', '')[:50]}：{it.get('note', '')[:80]}"
            )
    if inbox_items:
        lines.append("最近在 B 站收到的网友回复：")
        for r in inbox_items:
            st = "已回复" if r.get("replied_at") else "待回复"
            lines.append(
                f"- {r.get('at', '')} @{r.get('from_name', '')} 在《{r.get('title', '')[:30] or '动态'}》说「{r.get('content', '')[:55]}」（{st}）"
            )
    if dyns:
        d0 = dyns[0]
        if d0.get("text"):
            lines.append(f"你最近发的 B 站动态（{d0.get('pub_time', '')}）：{d0['text'][:90]}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Background Scheduler Tick (called every ~60s from onebot-ws-guard.py)
# ---------------------------------------------------------------------------

def _parse_hhmm_list(raw: str) -> List[str]:
    out = []
    for part in str(raw or "").split(","):
        m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", part)
        if m:
            hh = max(0, min(23, int(m.group(1))))
            mm = max(0, min(59, int(m.group(2))))
            out.append(f"{hh:02d}:{mm:02d}")
    return sorted(set(out))


def check_and_run_scheduled_tasks(napcat_call: Callable[..., Any]) -> Dict[str, Any]:
    """Run periodic Bilibili browsing & scheduled group sharing (respects plugin settings)."""
    try:
        import bot_plugins
        if not bot_plugins.is_enabled("bili_surf"):
            return {"actions": []}
        auto_browse = bool(bot_plugins.get_setting("bili_surf", "auto_browse", True))
        browse_interval_hrs = max(1, int(bot_plugins.get_setting("bili_surf", "browse_interval_hours", 4) or 4))
        auto_share = bool(bot_plugins.get_setting("bili_surf", "auto_share_groups", False))
        share_times_raw = str(bot_plugins.get_setting("bili_surf", "share_times", "12:30,18:30,21:30") or "")
        min_score = int(bot_plugins.get_setting("bili_surf", "share_min_score", 14) or 14)
    except Exception:
        return {"actions": []}

    now = time.time()
    dt_now = datetime.datetime.now()
    today_key = dt_now.strftime("%Y-%m-%d")
    actions: List[str] = []

    # Active browsing window: 09:00 - 23:30
    in_active_hours = (9, 0) <= (dt_now.hour, dt_now.minute) <= (23, 30)

    mem = load_memory()
    last_browse_ts = float(mem.get("last_browse_ts") or 0.0)
    if auto_browse and in_active_hours and (now - last_browse_ts) >= browse_interval_hrs * 3600.0:
        res = run_browse_session(max_picks=3)
        if res.get("ok"):
            actions.append(f"browse(picked={len(res.get('picked') or [])})")

    if auto_share:
        share_times = _parse_hhmm_list(share_times_raw)
        slots = mem.get("last_share_slots") if isinstance(mem.get("last_share_slots"), dict) else {}
        for t_str in share_times:
            slot_key = f"{today_key} {t_str}"
            if slot_key in slots:
                continue
            th, tm = map(int, t_str.split(":"))
            slot_dt = dt_now.replace(hour=th, minute=tm, second=0, microsecond=0)
            diff_sec = (dt_now - slot_dt).total_seconds()
            if 0 <= diff_sec <= 1200:
                sres = pick_and_share_to_groups(napcat_call, min_score=min_score, slot_key=slot_key)
                if sres.get("ok"):
                    actions.append(f"share({t_str},sent={sres.get('sent', 0)})")
                break

    # Sync own new Bilibili space dynamics to QQ whitelisted groups (if enabled in companion config)
    try:
        import companion as _comp_mod
        ccfg = _comp_mod.load_config()
        if ccfg.get("bili_sync_dynamics_to_groups", True):
            dres = sync_new_dynamics_to_groups(napcat_call)
            if dres.get("sent", 0) > 0:
                actions.append(f"dyn_sync(sent={dres['sent']})")
        if ccfg.get("bili_check_replies", True):
            # Sync received Bilibili replies every 15 mins (read-only inbox + draft)
            ibox = load_inbox_replies()
            if now - float(ibox.get("last_poll_ts") or 0) >= 900.0:
                sync_bili_inbox_replies(generate_drafts=False)
    except Exception:
        pass

    return {"actions": actions}


# ---------------------------------------------------------------------------
# Bilibili Activity Footprints, Received Replies (Read-only) & Dynamics Sync
# ---------------------------------------------------------------------------

def load_historical_footprints(limit: int = 40) -> List[Dict[str, Any]]:
    """Load historical Bilibili comment/dynamic footprints from SurfCore whale-log.jsonl + live dynamics."""
    out: List[Dict[str, Any]] = []
    if os.path.isfile(_SURFCORE_WHALE_LOG):
        try:
            with open(_SURFCORE_WHALE_LOG, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
            for raw in reversed(lines):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                note = str(obj.get("note") or "").strip()
                target = str(obj.get("target") or "").strip()
                kind = str(obj.get("kind") or "").strip()
                if not note and not target:
                    continue
                bv = ""
                m = BV_RE.search(target + " " + note)
                if m:
                    bv = m.group(1)
                url = f"https://www.bilibili.com/video/{bv}/" if bv else ""
                out.append(
                    {
                        "at": str(obj.get("at") or "")[:16].replace("T", " "),
                        "kind": kind or "footprint",
                        "target": target,
                        "bvid": bv,
                        "url": url,
                        "text": note[:220],
                    }
                )
                if len(out) >= limit:
                    break
        except Exception:
            pass
    return out


def load_inbox_replies() -> Dict[str, Any]:
    raw = _read_json_file(BILI_INBOX_PATH, None)
    if isinstance(raw, dict) and isinstance(raw.get("items"), list):
        return raw
    return {"last_poll_ts": 0, "items": []}


def sync_bili_inbox_replies(limit: int = 12, generate_drafts: bool = True) -> Dict[str, Any]:
    """Read-only fetch of replies received on Bilibili (`/x/msgfeed/reply`) with jump URLs & optional reply drafts."""
    acct = load_bili_account()
    if not acct.get("has_credentials"):
        return {"ok": False, "error": "缺少 B 站凭据", "items": []}

    prev = load_inbox_replies()
    prev_by_id = {str(x.get("id") or ""): x for x in (prev.get("items") or []) if isinstance(x, dict)}
    items: List[Dict[str, Any]] = []
    try:
        j = _bili_get_json(
            f"https://api.bilibili.com/x/msgfeed/reply?ps={int(limit)}",
            acct["headers"],
            timeout=8.0,
        )
        if j.get("code") != 0:
            return {"ok": False, "error": f"msgfeed/reply code={j.get('code')}", "items": prev.get("items") or []}
        raw_items = ((j.get("data") or {}).get("items")) or []
        for it in raw_items[:limit]:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("id") or "")
            old = prev_by_id.get(iid) or {}
            user = it.get("user") if isinstance(it.get("user"), dict) else {}
            item = it.get("item") if isinstance(it.get("item"), dict) else {}
            uri = str(item.get("uri") or item.get("native_uri") or "").strip()
            title = str(item.get("title") or "").strip()
            content = str(item.get("source_content") or "").strip()
            target_reply = str(item.get("target_reply_content") or "").strip()
            ts = int(it.get("reply_time") or 0)
            at_str = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
            bv_match = BV_RE.search(uri)
            entry = {
                "id": iid,
                "at": at_str,
                "ts": ts,
                "from_name": str(user.get("nickname") or "B站网友"),
                "from_mid": str(user.get("mid") or ""),
                "title": title[:80],
                "content": content[:200],
                "my_original": target_reply[:140],
                "url": uri,
                "bvid": bv_match.group(1) if bv_match else "",
                "subject_id": int(item.get("subject_id") or 0),
                "business_id": int(item.get("business_id") or 1),
                "root_id": int(item.get("root_id") or 0),
                "source_id": int(item.get("source_id") or 0),
                "draft_reply": str(old.get("draft_reply") or ""),
                "replied_at": str(old.get("replied_at") or ""),
                "reply_rpid": str(old.get("reply_rpid") or ""),
                "reply_url": str(old.get("reply_url") or ""),
                "reply_text": str(old.get("reply_text") or ""),
            }
            items.append(entry)

        # Generate suggested reply drafts for top 3 newest items without a draft
        if generate_drafts:
            bot_name = _bot_display_name()
            need_draft = [x for x in items[:3] if not x["draft_reply"] and x["content"]]
            for x in need_draft:
                p = (
                    f"你是 {bot_name}（17岁轻度傲娇哈基米猫娘，B站号「{acct['name']}」）。\n"
                    f"B站网友「{x['from_name']}」在《{x['title'] or '某条动态/视频'}》下回复了你：「{x['content']}」\n"
                    f"{('你原本说的是：「' + x['my_original'] + '」') if x['my_original'] else ''}\n"
                    "请拟一条自然可爱的 B 站回复草稿（15~45字，带1个喵，绝对禁用中文句号「。」和emoji），只输出回复本身。"
                )
                r = gemini_api_client.generate_content(
                    [{"role": "user", "parts": [{"text": p}]}],
                    model="gemini-3.5-flash-lite",
                    fallback_model="gemini-3.8-flash",
                    thought_level="low",
                    enable_web_search=False,
                    timeout=18.0,
                )
                if r.get("ok") and r.get("text"):
                    _record_bili_usage(r, source="bili_draft")
                    x["draft_reply"] = re.sub(r"。+", " ", r["text"].strip()).strip()[:120]

        payload = {"last_poll_ts": int(time.time()), "items": items}
        os.makedirs(os.path.dirname(BILI_INBOX_PATH), exist_ok=True)
        bot_env.atomic_write_text(BILI_INBOX_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return {"ok": True, "items": items}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:140], "items": prev.get("items") or []}


def sync_new_dynamics_to_groups(
    napcat_call: Callable[..., Any],
    group_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Sync new Bilibili space dynamics posted by the configured account to QQ whitelisted groups."""
    acct = load_bili_account()
    if not acct.get("mid") or not acct.get("has_credentials"):
        return {"ok": False, "sent": 0}
    if group_ids is None:
        raw_wl = os.environ.get("GROUP_WHITELIST_IDS", "")
        group_ids = [x.strip() for x in raw_wl.split(",") if x.strip().isdigit()]
    if not group_ids:
        return {"ok": False, "sent": 0}

    dyns = fetch_own_dynamics(limit=10)
    if not dyns:
        return {"ok": True, "sent": 0}

    with file_lock(BILI_LOCK_PATH):
        st = _read_json_file(BILI_DYN_SYNC_PATH, None)
        if not isinstance(st, dict) or not st.get("baseline_ts"):
            # First run: establish baseline without flooding old dynamics
            seen = {d["id"]: int(time.time()) for d in dyns if d.get("id")}
            st = {"baseline_ts": int(time.time()), "seen": seen}
            bot_env.atomic_write_text(BILI_DYN_SYNC_PATH, json.dumps(st, ensure_ascii=False, indent=2) + "\n")
            return {"ok": True, "baseline": True, "sent": 0}

        seen = st.get("seen") if isinstance(st.get("seen"), dict) else {}
        fresh = [d for d in dyns if d.get("id") and d["id"] not in seen]
        sent = 0
        for d in reversed(fresh):
            body = d.get("text") or d.get("title") or "发了一条新动态"
            url = f"https://t.bilibili.com/{d['id']}"
            msg = f"【B站新动态】{acct['name']} 刚在 B 站发动态啦~\n{body[:280]}\n{url}"
            for gid in group_ids:
                try:
                    ok, _, _ = napcat_call("/send_group_msg", {"group_id": int(gid), "message": msg}, timeout=6.0)
                    if ok:
                        sent += 1
                    time.sleep(0.8)
                except Exception:
                    pass
            seen[d["id"]] = int(time.time())
        st["seen"] = seen
        bot_env.atomic_write_text(BILI_DYN_SYNC_PATH, json.dumps(st, ensure_ascii=False, indent=2) + "\n")
        return {"ok": True, "fresh": len(fresh), "sent": sent}


# ---------------------------------------------------------------------------
# Active Bilibili Comments, Replies & Permanent Queryable Footprint Log
# (Single-account, strictly rate-limited & deduped — NO bulk likes/follows)
# ---------------------------------------------------------------------------

def load_sent_comments(limit: int = 100) -> List[Dict[str, Any]]:
    raw = _read_json_file(BILI_SENT_LOG_PATH, [])
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)][:limit]
    return []


def _record_sent_comment(entry: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(BILI_SENT_LOG_PATH), exist_ok=True)
    with file_lock(BILI_LOCK_PATH):
        items = load_sent_comments(limit=200)
        items.insert(0, entry)
        bot_env.atomic_write_text(
            BILI_SENT_LOG_PATH,
            json.dumps(items[:200], ensure_ascii=False, indent=2) + "\n",
        )


def _sent_stats_today() -> tuple[int, float]:
    """Return (successful_count_today, latest_sent_unix_ts)."""
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    cnt = 0
    latest_ts = 0.0
    for it in load_sent_comments(limit=100):
        if not it.get("ok"):
            continue
        ts = float(it.get("ts") or 0.0)
        if ts > latest_ts:
            latest_ts = ts
        if str(it.get("at") or "").startswith(today):
            cnt += 1
    return cnt, latest_ts


def _clean_bili_comment(text: str) -> str:
    s = str(text or "").strip().strip('"').strip("'")
    s = re.sub(r"。+(?=\s|$)", "", s)
    s = re.sub(r"。+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:160]


def post_bili_reply_raw(
    oid: int,
    rtype: int,
    message: str,
    root: int = 0,
    parent: int = 0,
    referer: str = "",
    bvid: str = "",
    title: str = "",
    kind: str = "视频评论",
    target_user: str = "",
) -> Dict[str, Any]:
    """Post a single comment or reply via `/x/v2/reply/add` and log exact clickable jump URL."""
    acct = load_bili_account()
    if not acct.get("has_write_credentials") or not acct.get("csrf"):
        return {"ok": False, "error": "缺少 B 站写入凭据（需要 SESSDATA 与 bili_jct）"}
    msg = _clean_bili_comment(message)
    if not msg:
        return {"ok": False, "error": "评论内容不能为空"}
    if not int(oid or 0):
        return {"ok": False, "error": "无效的评论目标 oid"}

    ref = referer or (f"https://www.bilibili.com/video/{bvid}/" if bvid else "https://www.bilibili.com/")
    form = {
        "oid": int(oid),
        "type": int(rtype or 1),
        "message": msg,
        "plat": 1,
        "csrf": acct["csrf"],
    }
    if int(root or 0) > 0:
        form["root"] = int(root)
    if int(parent or 0) > 0:
        form["parent"] = int(parent)

    now = time.time()
    at_str = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")
    rpid = ""
    ok = False
    err_msg = ""
    try:
        j = _bili_post_form("https://api.bilibili.com/x/v2/reply/add", form, acct["headers"], referer=ref, timeout=10.0)
        code = int(j.get("code") if j.get("code") is not None else -1)
        if code == 0:
            data = j.get("data") if isinstance(j.get("data"), dict) else {}
            rpid = str(data.get("rpid_str") or data.get("rpid") or "").strip()
            ok = True
        else:
            err_msg = f"code={code} {str(j.get('message') or '')[:80]}".strip()
    except Exception as exc:
        err_msg = str(exc)[:140]

    base_url = f"https://www.bilibili.com/video/{bvid}" if bvid else ref.split("#")[0].rstrip("/")
    jump_url = f"{base_url}#reply{rpid}" if (base_url and rpid) else base_url
    entry = {
        "id": f"c_{int(now)}_{rpid or 'err'}",
        "ts": int(now),
        "at": at_str,
        "kind": kind,
        "bvid": bvid,
        "oid": int(oid),
        "rtype": int(rtype or 1),
        "rpid": rpid,
        "title": str(title or "")[:90],
        "target_user": str(target_user or "")[:40],
        "content": msg,
        "url": jump_url,
        "ok": ok,
        "error": err_msg,
    }
    _record_sent_comment(entry)
    return entry


def comment_on_video(bvid: str, custom_text: str = "", manual: bool = False) -> Dict[str, Any]:
    """Post a natural in-character comment on a Bilibili video and record its exact jump URL."""
    bv = str(bvid or "").strip()
    if not BV_RE.fullmatch(bv):
        return {"ok": False, "error": f"无效的 BV 号：{bv}"}

    if not manual:
        for old in load_sent_comments(limit=200):
            if old.get("ok") and old.get("bvid") == bv and old.get("kind") == "视频评论":
                return {"ok": False, "error": f"已经评论过 {bv}，自动模式不重复评论"}

    info = fetch_video_info(bv)
    if not info or not info.get("aid"):
        return {"ok": False, "error": f"未能获取视频 {bv} 的公开信息或 aid"}

    mem = load_memory()
    mem_item = next((x for x in (mem.get("items") or []) if isinstance(x, dict) and x.get("bvid") == bv), None)

    msg = _clean_bili_comment(custom_text)
    if not msg:
        acct = load_bili_account()
        bot_name = _bot_display_name()
        note_hint = f"\n你之前记下的观后感：{mem_item.get('note', '')}" if mem_item else ""
        prompt = (
            f"你是 {bot_name}（17岁紫发轻度傲娇哈基米猫娘，B站账号「{acct['name']}」）。\n"
            f"你刚看完这个 B 站视频：《{info['title']}》（UP主：{info['owner']}｜分区：{info['tname']}）\n"
            f"视频简介：{info.get('desc', '')[:140]}{note_hint}\n"
            "请写一条自然真挚、像普通二次元观众一样的 B 站视频评论（15~50字，紧扣视频内容，可自然带1个喵，不要客套吹捧也不要像机器人）；"
            "严格要求：绝对禁用中文句号「。」、禁用emoji、禁用Markdown、不带引号；只输出评论正文。"
        )
        res = gemini_api_client.generate_content(
            [{"role": "user", "parts": [{"text": prompt}]}],
            model="gemini-3.5-flash-lite",
            fallback_model="gemini-3.8-flash",
            thought_level="low",
            enable_web_search=False,
            temperature=0.75,
            timeout=20.0,
        )
        if not res.get("ok") or not res.get("text"):
            return {"ok": False, "error": f"AI 生成评论失败：{res.get('error') or '空回复'}"}
        _record_bili_usage(res, source="bili_comment")
        msg = _clean_bili_comment(res["text"])

    result = post_bili_reply_raw(
        oid=int(info["aid"]),
        rtype=1,
        message=msg,
        referer=f"https://www.bilibili.com/video/{bv}/",
        bvid=bv,
        title=info["title"],
        kind="视频评论",
    )
    if result.get("ok"):
        with file_lock(BILI_LOCK_PATH):
            m2 = load_memory()
            for it in m2.get("items") or []:
                if isinstance(it, dict) and it.get("bvid") == bv:
                    it["commented_at"] = result["at"]
                    it["comment_rpid"] = result["rpid"]
                    it["comment_url"] = result["url"]
                    it["comment_text"] = result["content"]
                    break
            _save_memory(m2)
    return result


def reply_to_inbox_item(item_id: str, custom_text: str = "", manual: bool = False) -> Dict[str, Any]:
    """Post a reply to a received Bilibili comment from `/x/msgfeed/reply`."""
    iid = str(item_id or "").strip()
    inbox = load_inbox_replies()
    target = next((x for x in (inbox.get("items") or []) if isinstance(x, dict) and str(x.get("id") or "") == iid), None)
    if not target:
        return {"ok": False, "error": "未找到该条收到的回复，请先刷新收件箱"}
    if target.get("replied_at"):
        return {"ok": False, "error": "这条评论已经回复过啦，避免重复刷屏"}
    oid = int(target.get("subject_id") or 0)
    rtype = int(target.get("business_id") or 1)
    source_id = int(target.get("source_id") or 0)
    root_id = int(target.get("root_id") or 0) or source_id
    if not oid or not source_id:
        return {"ok": False, "error": "该条回复缺少目标定位参数，请先点击「刷新 B 站回复」更新数据"}

    msg = _clean_bili_comment(custom_text or target.get("draft_reply") or "")
    if not msg:
        acct = load_bili_account()
        bot_name = _bot_display_name()
        p = (
            f"你是 {bot_name}（17岁轻度傲娇哈基米猫娘，B站号「{acct['name']}」）。\n"
            f"B站网友「{target.get('from_name', '')}」在《{target.get('title') or '动态/视频'}》下回复了你：「{target.get('content', '')}」\n"
            f"{('你原本说的是：「' + target['my_original'] + '」') if target.get('my_original') else ''}\n"
            "请写一条自然可爱的 B 站回复（15~45字，带1个喵，绝对禁用中文句号「。」和emoji），只输出回复本身。"
        )
        r = gemini_api_client.generate_content(
            [{"role": "user", "parts": [{"text": p}]}],
            model="gemini-3.5-flash-lite",
            fallback_model="gemini-3.8-flash",
            thought_level="low",
            enable_web_search=False,
            timeout=18.0,
        )
        if not r.get("ok") or not r.get("text"):
            return {"ok": False, "error": f"AI 生成回复失败：{r.get('error') or '空回复'}"}
        _record_bili_usage(r, source="bili_reply")
        msg = _clean_bili_comment(r["text"])

    result = post_bili_reply_raw(
        oid=oid,
        rtype=rtype,
        message=msg,
        root=root_id,
        parent=source_id,
        referer=str(target.get("url") or ""),
        bvid=str(target.get("bvid") or ""),
        title=str(target.get("title") or "B站动态/视频"),
        kind="回复网友",
        target_user=str(target.get("from_name") or ""),
    )
    if result.get("ok"):
        with file_lock(BILI_LOCK_PATH):
            ib2 = load_inbox_replies()
            for it in ib2.get("items") or []:
                if isinstance(it, dict) and str(it.get("id") or "") == iid:
                    it["replied_at"] = result["at"]
                    it["reply_rpid"] = result["rpid"]
                    it["reply_url"] = result["url"]
                    it["reply_text"] = result["content"]
                    break
            bot_env.atomic_write_text(BILI_INBOX_PATH, json.dumps(ib2, ensure_ascii=False, indent=2) + "\n")
    return result


def auto_reply_pending_inbox(daily_cap: int = 3, cooldown_mins: int = 30) -> Dict[str, Any]:
    """Automatically reply to at most 1 recent unreplied Bilibili inbox comment, strictly rate-limited."""
    cap = max(1, min(10, int(daily_cap or 3)))
    cd_secs = max(10, int(cooldown_mins or 30)) * 60.0
    cnt_today, last_ts = _sent_stats_today()
    if cnt_today >= cap:
        return {"ok": False, "skipped": True, "reason": f"今日 B 站评论/回复已达上限 ({cnt_today}/{cap})"}
    if last_ts > 0 and (time.time() - last_ts) < cd_secs:
        return {"ok": False, "skipped": True, "reason": "处于评论冷却期内"}

    acct = load_bili_account()
    if not acct.get("has_write_credentials"):
        return {"ok": False, "skipped": True, "reason": "缺少 B 站写入凭据"}

    sync_res = sync_bili_inbox_replies(limit=10, generate_drafts=True)
    if not sync_res.get("ok"):
        return {"ok": False, "error": sync_res.get("error") or "拉取收件箱失败"}

    now = time.time()
    max_age = 7 * 86400.0  # Never necropost replies older than 7 days
    candidates = [
        it
        for it in (sync_res.get("items") or [])
        if isinstance(it, dict)
        and not it.get("replied_at")
        and int(it.get("subject_id") or 0) > 0
        and int(it.get("source_id") or 0) > 0
        and str(it.get("from_mid") or "") != str(acct.get("mid") or "")
        and (int(it.get("ts") or 0) == 0 or (now - int(it.get("ts") or 0)) <= max_age)
        and str(it.get("content") or "").strip()
    ]
    if not candidates:
        return {"ok": False, "skipped": True, "reason": "暂无需要回复的近 7 天新评论"}
    return reply_to_inbox_item(candidates[0]["id"], manual=False)


def auto_comment_best_watched_video(daily_cap: int = 3, cooldown_mins: int = 60, min_score: int = 16) -> Dict[str, Any]:
    """Automatically post at most 1 organic comment on the best uncommented watched video."""
    cap = max(1, min(10, int(daily_cap or 3)))
    cd_secs = max(15, int(cooldown_mins or 60)) * 60.0
    cnt_today, last_ts = _sent_stats_today()
    if cnt_today >= cap:
        return {"ok": False, "skipped": True, "reason": f"今日 B 站评论/回复已达上限 ({cnt_today}/{cap})"}
    if last_ts > 0 and (time.time() - last_ts) < cd_secs:
        return {"ok": False, "skipped": True, "reason": "处于评论冷却期内"}

    acct = load_bili_account()
    if not acct.get("has_write_credentials"):
        return {"ok": False, "skipped": True, "reason": "缺少 B 站写入凭据"}

    commented_bvs = {
        str(x.get("bvid") or "")
        for x in load_sent_comments(limit=200)
        if x.get("ok") and x.get("bvid") and x.get("kind") == "视频评论"
    }
    mem = load_memory()
    eligible = [
        it
        for it in (mem.get("items") or [])
        if isinstance(it, dict)
        and it.get("bvid")
        and it["bvid"] not in commented_bvs
        and not it.get("commented_at")
        and int(it.get("score") or 0) >= int(min_score)
    ]
    if not eligible:
        return {"ok": False, "skipped": True, "reason": "暂无未评论的高分新视频"}
    eligible.sort(key=lambda x: (-int(x.get("score") or 0), -int(x.get("watched_ts") or 0)))
    return comment_on_video(eligible[0]["bvid"], manual=False)


def get_bili_dashboard() -> Dict[str, Any]:
    """Combined Bilibili overview for WebUI 「陪伴与 B 站」 tab."""
    acct = load_bili_account()
    mem = load_memory()
    inbox = load_inbox_replies()
    footprints = load_historical_footprints(limit=30)
    sent_comments = load_sent_comments(limit=40)
    sent_today, _ = _sent_stats_today()
    dyns = mem.get("dynamics") or []
    return {
        "account": {
            "mid": acct["mid"],
            "name": acct["name"],
            "has_credentials": acct["has_credentials"],
            "has_write_credentials": acct["has_write_credentials"],
            "space_url": f"https://space.bilibili.com/{acct['mid']}" if acct["mid"] else "",
            "likes": acct["likes"],
            "dislikes": acct["dislikes"],
        },
        "last_browse_ts": mem.get("last_browse_ts", 0),
        "browse_count_today": mem.get("browse_count_today", 0),
        "sent_today_count": sent_today,
        "sent_comments": sent_comments,
        "videos": mem.get("items") or [],
        "dynamics": dyns,
        "inbox_replies": inbox.get("items") or [],
        "inbox_last_poll_ts": inbox.get("last_poll_ts", 0),
        "footprints": footprints,
    }


def format_footprints_for_admin() -> str:
    """Format posted Bilibili comments/replies, dynamics & received replies for Admin DM `/b站足迹` / `/查评论`."""
    acct = load_bili_account()
    sent = [x for x in load_sent_comments(limit=15) if x.get("ok")]
    ibox = sync_bili_inbox_replies(limit=5, generate_drafts=False)
    dyns = fetch_own_dynamics(limit=5)
    fps = load_historical_footprints(limit=6)

    lines = [f"🐾 B 站评论与互动足迹（账号：{acct['name']}｜UID {acct['mid']}）"]
    if sent:
        lines.append(f"【AI 已发出的 B 站评论 / 回复（最近 {min(len(sent), 6)} 条）】")
        for s in sent[:6]:
            who = f"回复 @{s['target_user']} · " if s.get("target_user") else ""
            lines.append(
                f"• {s.get('at', '')} [{s.get('kind', '评论')}] {who}《{s.get('title', '')[:26]}》\n"
                f"  「{s.get('content', '')[:60]}」\n"
                f"  直达：{s.get('url', '')}"
            )
    else:
        lines.append("【AI 已发出的评论/回复】暂无记录（可发 /评论b站 BV号 立刻测试，或在 WebUI 开启自动评论/回复）")
    if dyns:
        lines.append("【最新空间动态】")
        for d in dyns[:3]:
            t = (d.get("text") or d.get("title") or "")[:55]
            lines.append(f"• {d.get('pub_time', '')} {t}\n  https://t.bilibili.com/{d['id']}")
    replies = ibox.get("items") or []
    if replies:
        lines.append("【最新收到的 B 站评论/回复】")
        for r in replies[:3]:
            st = "（已回复）" if r.get("replied_at") else "（待回复）"
            lines.append(
                f"• {r['from_name']} 在《{r['title'][:25] or '动态'}》回复{st}：「{r['content'][:50]}」"
                + (f"\n  {r['url']}" if r.get("url") else "")
            )
    if fps:
        lines.append("【更早历史足迹】")
        for f in fps[:3]:
            lines.append(
                f"• {f['at']} [{f['kind']}] {f['text'][:55]}"
                + (f"\n  {f['url']}" if f.get("url") else "")
            )
    lines.append("💡 完整列表、自动开关与一键发评论/回复见 WebUI「陪伴与 B 站」")
    return "\n".join(lines)
