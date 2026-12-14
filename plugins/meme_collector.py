"""Find ChineseBQB stickers by local keyword search and add them to the shared pack."""

import base64
import json
import re
import sys
import threading
import time
import urllib.request

import bot_plugins
from bot_plugins import BotPlugin

_BASE = "https://zhaoolee.com/ChineseBQB/"
_MEDIA = re.compile(r"media/[0-9a-f]{64}\.(?:gif|png|jpe?g|webp)")
_TAG = re.compile(r"\[\[\s*QQ:COLLECT_MEME\s*:\s*([^\]\r\n]*)\]\]", re.I)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(path, limit):
    if path != "catalog/search.json" and not _MEDIA.fullmatch(path):
        raise ValueError("未知的图源路径")
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(_BASE + path, timeout=12) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("图源文件过大")
    return data


class MemeCollector(BotPlugin):
    id = "meme_collector"
    name = "AI 自主收藏表情包"
    description = "聊天时由 AI 自选关键词，在 ChineseBQB 搜索并收藏贴图到表情包库。"
    category = "interaction"
    order = 44
    builtin = False
    default_enabled = True
    requires = ("hakimi_memes",)
    related_views = ("memes",)
    token_impact = {
        "level": "low", "per_turn_tokens": 65, "per_session_tokens": 0,
        "background_llm": False, "extra_turns": False,
        "summary": "每轮提供简短收藏指令，在本地搜索目录，无额外模型调用。",
    }
    settings_schema = (
        {"key": "collection_limit", "type": "int", "label": "AI 收藏容量（张）",
         "default": 100, "min": 1, "max": 1000,
         "description": "只统计 AI 收藏的现存图片，手动上传和内置图片不占用容量。"},
    )

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._busy = False
        self._notices = {}
        self._catalog = []
        self._refresh_at = 0

    def _find(self, query, max_bytes):
        if time.monotonic() >= self._refresh_at:
            rows = json.loads(_fetch("catalog/search.json", 8 * 1024 * 1024))
            if not isinstance(rows, list):
                raise ValueError("图源目录格式异常")
            self._catalog = rows
            self._refresh_at = time.monotonic() + 3600
        words = query.casefold().split()
        best = None
        best_rank = None
        for row in self._catalog:
            if not isinstance(row, dict) or not _MEDIA.fullmatch(str(row.get("src", ""))):
                continue
            size = row.get("bytes")
            if not isinstance(size, int) or not 0 < size <= max_bytes:
                continue
            label = str(row.get("label", "")).casefold()
            category = str(row.get("categoryTitle", "")).casefold()
            if all(word in label or word in category for word in words):
                rank = (sum(word in label for word in words), -len(label))
                if best_rank is None or rank > best_rank:
                    best, best_rank = row, rank
        return best

    def _collect(self, query, limit):
        from webui import stores

        row = self._find(query, stores.MAX_MEME_IMAGE_BYTES)
        if row is None:
            return "没有匹配的表情，可换一个更短的关键词。"
        path = row["src"]
        data = _fetch(path, stores.MAX_MEME_IMAGE_BYTES)
        if not bot_plugins.is_enabled(self.id):
            return "收藏插件已关闭。"
        result = stores.add_meme({
            "name": query, "category": "AI 收藏",
            "keywords": f"{query} {row.get('categoryTitle', '')} {row.get('label', '')}",
            "image_base64": base64.b64encode(data).decode("ascii"),
        }, collection_source=_BASE + path, collection_limit=limit)
        sid = result["item"]["id"]
        return f"表情已在库中，可用 [[MEME:{sid}]] 发送。"

    def _remember(self, chat, notice):
        # Only the most recent outcome is relevant on the next turn in this chat.
        self._notices[chat] = notice
        if len(self._notices) > 128:
            del self._notices[next(iter(self._notices))]

    def _worker(self, chat, query, limit):
        notice = "这次收藏失败，可稍后重试。"
        try:
            notice = self._collect(query, limit)
        except Exception as exc:
            from webui.config_schema import StoreError
            if isinstance(exc, StoreError):
                notice = str(exc)
            sys.stderr.write(f"[meme-collector] {exc}\n")
        finally:
            with self._lock:
                self._remember(chat, notice)
                self._busy = False

    @staticmethod
    def _chat(ctx):
        return ("group", ctx.get("group_id")) if ctx.get("is_group") else ("dm", ctx.get("sender_id"))

    def on_prompt_sections(self, ctx, settings):
        with self._lock:
            notice = self._notices.pop(self._chat(ctx), "")
        hint = ("想收藏库里缺的表情时，自选一两个关键词，在回复末尾写 [[QQ:COLLECT_MEME:吃瓜]]，"
                "多个词用空格分开。后台按词找一张入库，等收藏结果再说成功。")
        return [hint, "上次找表情的结果：" + notice] if notice else [hint]

    def on_response_postprocess(self, text, ctx, settings):
        match = _TAG.search(text)
        if not match:
            return text
        cleaned = _TAG.sub("", text).strip() or "NO_REPLY"
        query = " ".join(match.group(1).split())
        chat = self._chat(ctx)
        if not re.fullmatch(r"[\w \-]{1,24}", query):
            return cleaned
        limit = int(settings.get("collection_limit", 100))
        with self._lock:
            if self._busy:
                self._remember(chat, "另一张表情正在收藏，请稍后再找。")
                return cleaned
            self._busy = True
            try:
                threading.Thread(target=self._worker, args=(chat, query, limit),
                                 name="meme-collector", daemon=True).start()
            except RuntimeError:
                self._busy = False
                self._remember(chat, "收藏任务启动失败，请稍后再试。")
        return cleaned
