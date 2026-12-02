#!/usr/bin/env python3
"""ACP (Agent Client Protocol, JSON-RPC 2.0 over stdio) backend for Gemini API.

Drop-in replacement for `agy acp` spawned by `agy-acp-wrapper.py` when
`LLM_BACKEND=gemini_api`. Preserves 100% of qq-bot-hakimi's wrapper features:
- `GEMINI.md` system instruction hot-reloading from session `cwd`
- Per-session persistent conversation history under `data/gemini_sessions/`
- Multimodal inline image content blocks (QQ images & GIF frames)
- Dynamic `thought_level` & `model` config options
- Automatic fallback (`GEMINI_MODEL` -> `GEMINI_FALLBACK_MODEL`)
- `/compact` & `/compress` context compaction
- Real Gemini API `usage_update` & turn `usage` reporting to `token_usage.py`
- `session/cancel` interruption
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bot_env  # noqa: E402,F401
import gemini_api_client  # noqa: E402

try:
    import bot_plugins  # noqa: E402
except Exception:
    bot_plugins = None  # type: ignore[assignment]

try:
    import bot_permissions  # noqa: E402
except Exception:
    bot_permissions = None  # type: ignore[assignment]

SESSIONS_DIR = os.path.join(_SCRIPT_DIR, "data", "gemini_sessions")
MAX_STORED_TURNS = 36   # trigger batch-trim at 18 exchanges (keeps prefix cache hot for 11 consecutive turns!)
TRIM_TARGET_TURNS = 14  # trim down to 7 exchanges in ONE batch so message #0 stays stable across 11 turns
KEEP_IMAGE_TURNS = 1    # keep inline base64 images only for the newest user turn
CONTEXT_WINDOW_SIZE = 1000000

_SAFE_SID_RE = re.compile(r"[^0-9A-Za-z._-]")

_AVAILABLE_MODELS = [
    ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
    ("gemini-3.8-flash", "Gemini 3.8 Flash"),
    ("gemini-3.5-flash-lite", "Gemini 3.5 Flash-Lite"),
    ("gemini-4-neon", "Gemini 4 Neon"),
    ("gemini-4-carbon", "Gemini 4 Carbon"),
    ("gemini-4-argon", "Gemini 4 Argon"),
    ("gemini-2.5-flash", "Gemini 2.5 Flash"),
    ("gemini-2.5-pro", "Gemini 2.5 Pro"),
]

_THOUGHT_LEVELS = [
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
    ("xhigh", "XHigh"),
]


def _safe_sid(session_id: str) -> str:
    s = _SAFE_SID_RE.sub("_", str(session_id or "").strip())
    return s[:96] or "default"


def _session_file(session_id: str) -> str:
    return os.path.join(SESSIONS_DIR, f"{_safe_sid(session_id)}.json")


def _is_admin_cwd(cwd: str) -> bool:
    return os.path.basename(os.path.normpath(cwd or "")).lower() == "workspace"


def _default_model_for_cwd(cwd: str) -> str:
    if _is_admin_cwd(cwd):
        dm_model = os.environ.get("GEMINI_ADMIN_DM_MODEL", "").strip()
        if dm_model:
            return dm_model
    return gemini_api_client.get_primary_model()


def _fallback_model_for(cur_model: str) -> str:
    fb = gemini_api_client.get_fallback_model()
    if fb:
        return fb if fb != cur_model else ""
    if cur_model == "gemini-3.8-flash":
        return "gemini-3.5-flash-lite"
    return "gemini-3.5-flash-lite" if cur_model != "gemini-3.5-flash-lite" else ""


def _read_system_instruction(cwd: str) -> str:
    """Read GEMINI.md from the session's cwd (hot-reloaded every turn)."""
    candidates = []
    if cwd:
        candidates.append(os.path.join(cwd, "GEMINI.md"))
    candidates.append(os.path.join(_SCRIPT_DIR, "chat-sandbox", "GEMINI.md"))
    candidates.append(os.path.join(_SCRIPT_DIR, "workspace", "GEMINI.md"))
    content = ""
    chosen_path = ""
    for path in candidates:
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8-sig") as fh:
                    text = fh.read().strip()
                if text:
                    content = text
                    chosen_path = path
                    break
        except OSError:
            continue
    # Admin DM reads workspace/GEMINI.md directly; append enabled custom plugin fragments
    # (e.g. hakimi_memes sticker catalog) if not already compiled into chat-sandbox/GEMINI.md.
    if content and bot_plugins is not None and "chat-sandbox" not in os.path.normpath(chosen_path).lower():
        try:
            extra_parts: list[str] = []
            for inst in bot_plugins.list_plugins():
                if getattr(inst, "builtin", False):
                    continue
                if not bot_plugins.is_enabled(inst.id):
                    continue
                frag_fn = getattr(inst, "get_system_prompt_fragment", None)
                if callable(frag_fn):
                    frag = str(frag_fn(bot_plugins.get_settings(inst.id)) or "").strip()
                    if frag and frag not in content:
                        extra_parts.append(frag)
            if extra_parts:
                content = content + "\n\n" + "\n\n".join(extra_parts)
        except Exception:
            pass
    return content


def _infer_turn_context(plain_text: str, cwd: str) -> tuple[str, str | None, bool]:
    """Infer (actor_role, group_id, is_dm) from wrapper state tag / CC_SESSION_KEY / cwd."""
    is_admin_cwd = _is_admin_cwd(cwd)
    sk = os.environ.get("CC_SESSION_KEY", "").strip()
    is_group = sk.startswith("qq:g:")
    group_id = sk[5:].strip() if is_group else None
    is_dm = not is_group
    actor_role = "admin" if is_admin_cwd else "member"
    m = re.search(r"\[本轮状态:[^\]]*动作权限按「([^」]+)」\]", plain_text or "")
    if m:
        lbl = m.group(1)
        if "管理员" in lbl:
            actor_role = "admin"
        elif "自主" in lbl:
            actor_role = "autonomous"
        else:
            actor_role = "member"
    if not group_id:
        m_cc = re.search(r"\[cc-connect\b[^\]]*\bchat_id=(\d+)", plain_text or "")
        if m_cc and not is_admin_cwd:
            # Check if scene mentions 群聊
            if "群聊" in (plain_text or "")[:300]:
                group_id = m_cc.group(1)
                is_dm = False
    return actor_role, group_id, is_dm


def _should_enable_web_search(
    actor_role: str = "member",
    group_id: str | None = None,
    is_dm: bool = False,
) -> bool:
    if not gemini_api_client.web_search_env_enabled():
        return False
    if bot_plugins is None or bot_permissions is None:
        sys.stderr.write("[gemini-acp] web search disabled: permission or plugin module unavailable\n")
        return False
    try:
        return bot_plugins.is_enabled("web_search") and bot_permissions.is_allowed(
            "web_search",
            actor_role=actor_role or "member",
            group_id=group_id,
            is_dm=bool(is_dm),
        )
    except Exception as exc:
        sys.stderr.write(f"[gemini-acp] web search permission check failed: {exc}\n")
        return False


def _strip_old_images(contents: list[dict[str, Any]], keep_last_user_turns: int = KEEP_IMAGE_TURNS) -> list[dict[str, Any]]:
    """Drop base64 inlineData from older user turns so sessions stay compact."""
    user_indices = [i for i, item in enumerate(contents) if item.get("role") == "user"]
    keep_set = set(user_indices[-keep_last_user_turns:]) if keep_last_user_turns > 0 else set()
    cleaned: list[dict[str, Any]] = []
    for idx, item in enumerate(contents):
        role = item.get("role", "user")
        parts = item.get("parts") or []
        if role == "user" and idx not in keep_set:
            new_parts = []
            dropped_imgs = 0
            for p in parts:
                if isinstance(p, dict) and "inlineData" in p:
                    dropped_imgs += 1
                else:
                    new_parts.append(p)
            if dropped_imgs and not any(isinstance(p, dict) and p.get("text") for p in new_parts):
                new_parts.append({"text": f"[历史图片 x{dropped_imgs}]"})
            cleaned.append({"role": role, "parts": new_parts or [{"text": ""}]})
        else:
            cleaned.append(item)
    return cleaned


def _trim_history(contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Batch-trim history only when exceeding MAX_STORED_TURNS down to TRIM_TARGET_TURNS.

    Dropping a batch at once (instead of sliding 1 entry every turn) keeps message #0
    stable across 5+ consecutive turns so Vertex AI implicit prefix caching stays warm
    (90% cheaper cached input tokens).
    """
    if len(contents) <= MAX_STORED_TURNS:
        return contents
    trimmed = contents[-TRIM_TARGET_TURNS:]
    # Ensure conversation starts with a user turn (Gemini API requirement)
    while trimmed and trimmed[0].get("role") != "user":
        trimmed = trimmed[1:]
    return trimmed


def _acp_blocks_to_gemini_parts(blocks: list[Any]) -> tuple[list[dict[str, Any]], str]:
    """Convert ACP prompt blocks to Gemini `parts` and extract plain text."""
    parts: list[dict[str, Any]] = []
    texts: list[str] = []
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        btype = str(blk.get("type") or "").strip().lower()
        if btype == "text":
            txt = str(blk.get("text") or "")
            if txt:
                parts.append({"text": txt})
                texts.append(txt)
        elif btype == "image":
            b64 = str(blk.get("data") or "").strip()
            mime = str(blk.get("mimeType") or "image/jpeg").strip() or "image/jpeg"
            if b64:
                parts.append({"inlineData": {"mimeType": mime, "data": b64}})
        elif btype == "resource":
            res = blk.get("resource") or {}
            if isinstance(res, dict) and res.get("text"):
                txt = str(res["text"])
                parts.append({"text": txt})
                texts.append(txt)
    if not parts:
        parts.append({"text": ""})
    return parts, "\n".join(texts).strip()


class SessionState:
    def __init__(self, session_id: str, cwd: str, model: str, thought_level: str):
        self.session_id = session_id
        self.cwd = cwd
        self.model = model
        self.thought_level = thought_level
        self.contents: list[dict[str, Any]] = []
        self.last_used_tokens: int = 0
        self.lock = threading.Lock()
        self.prompt_lock = threading.Lock()
        self.cancel_event = threading.Event()

    def build_config_options(self) -> list[dict[str, Any]]:
        model_opts = [{"value": mid, "name": label} for mid, label in _AVAILABLE_MODELS]
        known_ids = {mid for mid, _ in _AVAILABLE_MODELS}
        if self.model and self.model not in known_ids:
            model_opts.insert(0, {"value": self.model, "name": self.model})
        return [
            {
                "id": "model",
                "name": "Model",
                "category": "model",
                "type": "select",
                "currentValue": self.model,
                "options": model_opts,
            },
            {
                "id": "thought_level",
                "name": "Thinking Level",
                "category": "thought_level",
                "type": "select",
                "currentValue": self.thought_level,
                "options": [{"value": v, "name": n} for v, n in _THOUGHT_LEVELS],
            },
        ]

    def build_models_info(self) -> dict[str, Any]:
        avail = [{"modelId": mid, "name": label} for mid, label in _AVAILABLE_MODELS]
        if self.model and not any(m["modelId"] == self.model for m in avail):
            avail.insert(0, {"modelId": self.model, "name": self.model})
        return {
            "currentModelId": self.model,
            "availableModels": avail,
        }

    def save(self) -> None:
        try:
            os.makedirs(SESSIONS_DIR, exist_ok=True)
            data = {
                "session_id": self.session_id,
                "cwd": self.cwd,
                "model": self.model,
                "thought_level": self.thought_level,
                "last_used_tokens": self.last_used_tokens,
                "updated_at": int(time.time()),
                "contents": _strip_old_images(_trim_history(self.contents)),
            }
            payload = json.dumps(data, ensure_ascii=False)
            bot_env.atomic_write_text(_session_file(self.session_id), payload)
        except Exception as exc:
            sys.stderr.write(f"[gemini-acp] save session error: {exc}\n")

    @classmethod
    def load_or_create(cls, session_id: str, cwd: str, default_model: str, default_level: str) -> "SessionState":
        path = _session_file(session_id)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    st = cls(
                        session_id=session_id,
                        cwd=cwd or str(raw.get("cwd") or ""),
                        model=str(raw.get("model") or default_model),
                        thought_level=str(raw.get("thought_level") or default_level),
                    )
                    if isinstance(raw.get("contents"), list):
                        st.contents = _trim_history(raw["contents"])
                    st.last_used_tokens = int(raw.get("last_used_tokens") or 0)
                    return st
            except Exception as exc:
                sys.stderr.write(f"[gemini-acp] load session {session_id} failed: {exc}\n")
        return cls(session_id=session_id, cwd=cwd, model=default_model, thought_level=default_level)


class GeminiAcpServer:
    def __init__(self) -> None:
        self.write_lock = threading.Lock()
        self.sessions_lock = threading.Lock()
        self.sessions: dict[str, SessionState] = {}
        self.default_model = gemini_api_client.get_primary_model()
        self.default_level = os.environ.get("AGY_THOUGHT_LEVEL", "medium").strip() or "medium"

    def send(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self.write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def send_result(self, msg_id: Any, result: dict[str, Any]) -> None:
        self.send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def send_error(self, msg_id: Any, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})

    def emit_update(self, session_id: str, update: dict[str, Any]) -> None:
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": session_id, "update": update},
            }
        )

    def emit_text(self, session_id: str, text: str) -> None:
        if not text:
            return
        self.emit_update(
            session_id,
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        )

    def emit_usage(self, session_id: str, used: int, size: int = CONTEXT_WINDOW_SIZE) -> None:
        self.emit_update(
            session_id,
            {
                "sessionUpdate": "usage_update",
                "used": max(0, int(used)),
                "size": max(1, int(size)),
            },
        )

    def _get_or_init_session(self, session_id: str, cwd: str = "") -> SessionState:
        with self.sessions_lock:
            st = self.sessions.get(session_id)
            if st is None:
                st = SessionState.load_or_create(
                    session_id=session_id,
                    cwd=cwd,
                    default_model=_default_model_for_cwd(cwd) if cwd else self.default_model,
                    default_level=self.default_level,
                )
                self.sessions[session_id] = st
            elif cwd:
                st.cwd = cwd
            return st

    def handle_initialize(self, msg_id: Any, params: dict[str, Any]) -> None:
        proto = params.get("protocolVersion") or 1
        self.send_result(
            msg_id,
            {
                "protocolVersion": proto,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {
                        "image": True,
                        "audio": False,
                        "embeddedContext": True,
                    },
                },
                "agentInfo": {
                    "name": "gemini-api-acp",
                    "title": "Gemini API ACP Backend",
                    "version": "1.0.0",
                },
            },
        )

    def handle_session_new(self, msg_id: Any, params: dict[str, Any]) -> None:
        cwd = str(params.get("cwd") or "")
        sid = str(params.get("sessionId") or "").strip() or f"gem_{uuid.uuid4().hex[:16]}"
        st = SessionState(
            session_id=sid,
            cwd=cwd,
            model=_default_model_for_cwd(cwd),
            thought_level=self.default_level,
        )
        with self.sessions_lock:
            self.sessions[sid] = st
        st.save()
        self.send_result(
            msg_id,
            {
                "sessionId": sid,
                "configOptions": st.build_config_options(),
                "models": st.build_models_info(),
                "modes": {
                    "currentModeId": "default",
                    "availableModes": [{"id": "default", "name": "Default"}],
                },
            },
        )

    def handle_session_load(self, msg_id: Any, params: dict[str, Any]) -> None:
        cwd = str(params.get("cwd") or "")
        sid = str(params.get("sessionId") or "").strip() or f"gem_{uuid.uuid4().hex[:16]}"
        st = self._get_or_init_session(sid, cwd=cwd)
        self.send_result(
            msg_id,
            {
                "sessionId": sid,
                "configOptions": st.build_config_options(),
                "models": st.build_models_info(),
                "modes": {
                    "currentModeId": "default",
                    "availableModes": [{"id": "default", "name": "Default"}],
                },
            },
        )

    def handle_set_config_option(self, msg_id: Any, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "").strip()
        cfg_id = str(params.get("configId") or "").strip().lower()
        val = str(params.get("value") or "").strip()
        if not sid:
            self.send_error(msg_id, -32602, "missing sessionId")
            return
        st = self._get_or_init_session(sid)
        with st.lock:
            if cfg_id == "thought_level" and val:
                st.thought_level = val
            elif cfg_id == "model" and val:
                st.model = val
            st.save()
            opts = st.build_config_options()
        self.emit_update(sid, {"sessionUpdate": "config_option_update", "configOptions": opts})
        self.send_result(msg_id, {"configOptions": opts})

    def handle_compact(self, msg_id: Any, st: SessionState) -> None:
        with st.lock:
            history_snapshot = list(st.contents)
            sid = st.session_id
            cwd = st.cwd
        if not history_snapshot:
            self.emit_text(sid, "上下文已压缩")
            self.emit_usage(sid, 0)
            self.send_result(msg_id, {"stopReason": "end_turn"})
            return

        compact_prompt = (
            "请把以上对话压缩成一份简洁准确的中文摘要，保留：当前正在聊的话题、重要事实、群友/主人的关键信息和未完待续的梗。"
            "控制在 400 字以内，只输出摘要正文。"
        )
        req_contents = _strip_old_images(history_snapshot, keep_last_user_turns=0)
        req_contents.append({"role": "user", "parts": [{"text": compact_prompt}]})
        res = gemini_api_client.generate_content(
            req_contents,
            system_instruction=_read_system_instruction(cwd),
            model=gemini_api_client.get_fallback_model(),
            fallback_model=st.model,
            thought_level="low",
            enable_web_search=False,
            timeout=60.0,
        )
        summary = (res.get("text") or "").strip() if res.get("ok") else ""
        if not summary:
            error = res.get("error") or "Gemini returned an empty summary"
            sys.stderr.write(f"[gemini-acp] compact failed: {error}\n")
            self.emit_text(sid, "上下文压缩失败，已保留原对话。")
            self.send_result(msg_id, {"stopReason": "end_turn", "usage": res.get("usage") or {}})
            return
        with st.lock:
            st.contents = [
                {"role": "user", "parts": [{"text": f"[此前对话摘要]\n{summary}"}]},
                {"role": "model", "parts": [{"text": "好的，我记住了上面的前文摘要。"}]},
            ]
            st.last_used_tokens = max(500, len(summary) * 2)
            st.save()
        self.emit_usage(sid, st.last_used_tokens)
        self.emit_text(sid, "上下文已压缩")
        self.send_result(msg_id, {"stopReason": "end_turn", "usage": res.get("usage") or {}})

    def _run_prompt_worker(self, msg_id: Any, params: dict[str, Any]) -> None:
        try:
            self._run_prompt_worker_inner(msg_id, params)
        except Exception as exc:
            sys.stderr.write(f"[gemini-acp] prompt worker crashed: {type(exc).__name__}: {exc}\n")
            sys.stderr.flush()
            sid = str(params.get("sessionId") or "").strip()
            if sid:
                self.emit_text(sid, f"[Gemini API 内部异常] {type(exc).__name__}: {exc}")
            self.send_result(msg_id, {"stopReason": "end_turn"})

    def _run_prompt_worker_inner(self, msg_id: Any, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "").strip()
        blocks = params.get("prompt")
        if not sid or not isinstance(blocks, list):
            self.send_error(msg_id, -32602, "invalid session/prompt params")
            return

        sys.stderr.write(f"[gemini-acp] prompt start session={sid} blocks={len(blocks)}\n")
        sys.stderr.flush()

        st = self._get_or_init_session(sid)
        with st.prompt_lock:
            self._run_prompt_serial(msg_id, st, blocks)

    def _run_prompt_serial(self, msg_id: Any, st: SessionState, blocks: list[Any]) -> None:
        sid = st.session_id
        st.cancel_event.clear()

        parts, plain_text = _acp_blocks_to_gemini_parts(blocks)
        low_cmd = plain_text.strip().lower()
        if low_cmd.startswith("/compact") or low_cmd.startswith("/compress"):
            self.handle_compact(msg_id, st)
            return

        with st.lock:
            req_contents = _strip_old_images(list(st.contents), keep_last_user_turns=KEEP_IMAGE_TURNS - 1)
            req_contents.append({"role": "user", "parts": parts})
            cur_model = st.model or gemini_api_client.get_primary_model()
            cur_level = st.thought_level or self.default_level
            cwd = st.cwd

        # Budget guard auto-downgrade (Tier 1 >=100% -> 3.8-flash; Tier 2 >=200% -> 3.5-flash-lite)
        cur_fallback = _fallback_model_for(cur_model)
        try:
            is_admin_cwd = _is_admin_cwd(cwd)
            if not is_admin_cwd:
                import billing as _billing_mod
                verdict = _billing_mod.evaluate_budget_guard(is_admin=False, is_group=True)
                forced = str(verdict.get("force_model") or "").strip()
                tier = int(verdict.get("tier") or 0)
                if forced and forced != cur_model:
                    sys.stderr.write(
                        f"[gemini-acp] session={sid} budget tier-{tier} downgrade {cur_model} -> {forced} "
                        f"({verdict.get('reason')})\n"
                    )
                    sys.stderr.flush()
                    cur_model = forced
                if tier >= 2 and forced:
                    # Keep fallback pinned to Flash-Lite too, and lower thinking effort for max savings
                    cur_fallback = forced
                    cur_level = "low"
        except Exception:
            pass

        sys_inst = _read_system_instruction(cwd)
        actor_role, group_id, is_dm = _infer_turn_context(plain_text, cwd)
        enable_search = _should_enable_web_search(
            actor_role=actor_role,
            group_id=group_id,
            is_dm=is_dm,
        )

        res = gemini_api_client.generate_content(
            req_contents,
            system_instruction=sys_inst,
            model=cur_model,
            fallback_model=cur_fallback,
            thought_level=cur_level,
            enable_web_search=enable_search,
        )

        if st.cancel_event.is_set():
            self.send_result(msg_id, {"stopReason": "cancelled"})
            return

        if not res.get("ok"):
            err_text = str(res.get("error") or "Gemini API request failed")
            sys.stderr.write(f"[gemini-acp] session={sid} API error: {err_text}\n")
            sys.stderr.flush()
            self.emit_text(sid, f"[Gemini API 错误] {err_text}")
            self.send_result(msg_id, {"stopReason": "end_turn", "usage": res.get("usage") or {}})
            return

        reply_text = (res.get("text") or "").strip()
        usage = res.get("usage") or {}
        actual_model = str(res.get("model") or cur_model)

        if actual_model and actual_model != cur_model:
            with st.lock:
                opts = st.build_config_options()
            for o in opts:
                if o.get("id") == "model":
                    o["currentValue"] = actual_model
            self.emit_update(sid, {"sessionUpdate": "config_option_update", "configOptions": opts})

        used_ctx = int(usage.get("promptTokenCount") or 0) + int(usage.get("outputTokens") or 0)
        did_trim = False
        with st.lock:
            st.contents.append({"role": "user", "parts": parts})
            st.contents.append({"role": "model", "parts": [{"text": reply_text or "NO_REPLY"}]})
            before_len = len(st.contents)
            trimmed = _trim_history(st.contents)
            did_trim = len(trimmed) < before_len
            st.contents = _strip_old_images(trimmed)
            if used_ctx > 0:
                st.last_used_tokens = used_ctx
            st.save()

        if did_trim:
            self.emit_update(sid, {"sessionUpdate": "history_trimmed"})

        if used_ctx > 0:
            self.emit_usage(sid, used_ctx)
        self.emit_text(sid, reply_text or "NO_REPLY")
        sys.stderr.write(
            f"[gemini-acp] prompt done session={sid} model={actual_model} "
            f"ms={res.get('duration_ms', 0)} reply_len={len(reply_text)}\n"
        )
        sys.stderr.flush()
        self.send_result(
            msg_id,
            {
                "stopReason": "end_turn",
                "usage": usage,
            },
        )

    def handle_cancel(self, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "").strip()
        if not sid:
            return
        with self.sessions_lock:
            st = self.sessions.get(sid)
        if st is not None:
            st.cancel_event.set()

    def serve_forever(self) -> None:
        for stream, extra in ((sys.stdin, {}), (sys.stdout, {"newline": "\n"}), (sys.stderr, {})):
            if stream is not None and hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace", **extra)
                except Exception:
                    pass

        sys.stderr.write(
            f"[gemini-acp] started primary={self.default_model} "
            f"fallback={gemini_api_client.get_fallback_model()} "
            f"key_set={bool(gemini_api_client.get_api_key())}\n"
        )
        sys.stderr.flush()

        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue

            method = str(obj.get("method") or "")
            msg_id = obj.get("id")
            params = obj.get("params") if isinstance(obj.get("params"), dict) else {}

            try:
                if method == "initialize":
                    self.handle_initialize(msg_id, params)
                elif method == "session/new":
                    self.handle_session_new(msg_id, params)
                elif method in ("session/load", "session/resume"):
                    self.handle_session_load(msg_id, params)
                elif method == "session/set_config_option":
                    self.handle_set_config_option(msg_id, params)
                elif method == "session/set_mode":
                    if msg_id is not None:
                        self.send_result(msg_id, {"mode": params.get("modeId") or params.get("mode") or "default"})
                elif method == "session/cancel":
                    self.handle_cancel(params)
                elif method == "session/prompt":
                    threading.Thread(
                        target=self._run_prompt_worker,
                        args=(msg_id, params),
                        daemon=True,
                    ).start()
                elif msg_id is not None:
                    self.send_result(msg_id, {})
            except Exception as exc:
                sys.stderr.write(f"[gemini-acp] unhandled error for {method}: {exc}\n")
                sys.stderr.flush()
                if msg_id is not None:
                    self.send_error(msg_id, -32603, str(exc))


if __name__ == "__main__":
    GeminiAcpServer().serve_forever()
