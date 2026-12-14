#!/usr/bin/env python3
"""Pure-stdlib Google Gemini Developer API (REST v1beta) client.

Shared by `gemini_acp_backend.py` (chat/ACP turns) and
`memory_engine/consolidate.py` (structured JSON memory extraction / Sleep).

Environment variables (loaded from bot.env via bot_env):
- LLM_BACKEND: "gemini_api" | "agy" | "auto" (default "auto": uses gemini_api
  when GEMINI_API_KEY is set or LLM_BACKEND=gemini_api)
- GEMINI_API_KEY: Google AI Studio / Gemini Developer API key
- GEMINI_API_BASE_URL: default "https://generativelanguage.googleapis.com"
- GEMINI_MODEL: primary chat model (default "gemini-4-hydrogen")
- GEMINI_FALLBACK_MODEL: fallback chat model (default "gemini-3.8-flash")
- GEMINI_TIMEOUT_SECS: HTTP request timeout seconds (default 90)
- GEMINI_WEB_SEARCH: "1" (default) enables Google Search grounding when allowed
- GEMINI_SAFETY_BLOCK_NONE: "1" (default) sets safety thresholds to BLOCK_NONE
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

try:
    import bot_env  # noqa: E402,F401
except Exception:
    bot_env = None  # type: ignore[assignment]

DEFAULT_AISTUDIO_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_VERTEX_BASE_URL = "https://aiplatform.googleapis.com"
DEFAULT_BASE_URL = DEFAULT_AISTUDIO_BASE_URL
DEFAULT_PRIMARY_MODEL = "gemini-4-hydrogen"
DEFAULT_FALLBACK_MODEL = "gemini-3.8-flash"
DEFAULT_VERTEX_LOCATION = "global"

_CLOUD_PLATFORM_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
_OAUTH_LOCK = threading.Lock()
_OAUTH_CACHE: dict[str, Any] = {
    "source": "",
    "creds": None,
    "project_id": "",
    "gcloud_token": "",
    "gcloud_expires_at": 0.0,
}


def resolve_gcloud_bin() -> str:
    found = shutil.which("gcloud")
    if found:
        return found
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        for cand in (
            os.path.join(local_app, "Google", "Cloud SDK", "google-cloud-sdk", "bin", "gcloud.cmd"),
            r"C:\Program Files (x86)\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
            r"C:\Program Files\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
        ):
            if cand and os.path.isfile(cand):
                return cand
    return ""


def _has_gcloud_user_creds() -> bool:
    if not resolve_gcloud_bin():
        return False
    cfg_dir = (
        os.path.join(os.environ.get("APPDATA", ""), "gcloud")
        if os.name == "nt"
        else os.path.expanduser("~/.config/gcloud")
    )
    return os.path.isfile(os.path.join(cfg_dir, "credentials.db")) or os.path.isfile(
        os.path.join(cfg_dir, "access_tokens.db")
    )

_PLACEHOLDER_PREFIXES = ("<", "YOUR_", "REPLACE_", "PUT_")

_SAFETY_CATEGORIES = (
    "HARM_CATEGORY_HARASSMENT",
    "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    "HARM_CATEGORY_DANGEROUS_CONTENT",
)

_RETRYABLE_HTTP_CODES = frozenset({404, 408, 429, 500, 502, 503, 504})
_BLOCKED_FINISH_REASONS = frozenset({
    "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII",
    "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION", "MODEL_ARMOR",
})


def _reload_bot_env_value(key: str, default: str = "") -> str:
    """Read an env var, checking disk bot.env if os.environ has an empty value."""
    val = os.environ.get(key)
    if val is not None and str(val).strip():
        return str(val).strip()
    if bot_env is not None:
        try:
            env_path = os.path.join(_SCRIPT_DIR, "bot.env")
            if os.path.isfile(env_path):
                parsed = bot_env.parse_file(env_path)
                disk_val = str(parsed.get(key, "") or "").strip()
                if disk_val:
                    return disk_val
        except Exception:
            pass
    return default


def is_placeholder_key(val: str) -> bool:
    s = str(val or "").strip()
    if not s:
        return True
    upper = s.upper()
    if any(upper.startswith(p) for p in _PLACEHOLDER_PREFIXES):
        return True
    if s.startswith("<") and s.endswith(">"):
        return True
    return False


def get_api_key() -> str:
    val = _reload_bot_env_value("GEMINI_API_KEY", "")
    return "" if is_placeholder_key(val) else val


def get_vertex_credentials_path() -> str:
    raw = _reload_bot_env_value("VERTEX_CREDENTIALS_JSON", "") or os.environ.get(
        "GOOGLE_APPLICATION_CREDENTIALS", ""
    ).strip()
    if not raw:
        default_sa = os.path.join(_SCRIPT_DIR, "data", "vertex-sa.json")
        if os.path.isfile(default_sa):
            return default_sa
        return ""
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        expanded = os.path.join(_SCRIPT_DIR, expanded)
    return expanded


def get_vertex_project_id() -> str:
    proj = _reload_bot_env_value("VERTEX_PROJECT_ID", "")
    if proj:
        return proj
    cred_path = get_vertex_credentials_path()
    if cred_path and os.path.isfile(cred_path):
        try:
            with open(cred_path, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                p = str(data.get("project_id") or data.get("quota_project_id") or "").strip()
                if p:
                    return p
        except Exception:
            pass
    return ""


def get_vertex_location() -> str:
    return _reload_bot_env_value("VERTEX_LOCATION", DEFAULT_VERTEX_LOCATION) or DEFAULT_VERTEX_LOCATION


def has_vertex_oauth_credentials() -> bool:
    cred_path = get_vertex_credentials_path()
    if cred_path and os.path.isfile(cred_path):
        return True
    adc_win = os.path.join(os.environ.get("APPDATA", ""), "gcloud", "application_default_credentials.json")
    adc_posix = os.path.expanduser("~/.config/gcloud/application_default_credentials.json")
    if os.path.isfile(adc_win) or os.path.isfile(adc_posix):
        return True
    return _has_gcloud_user_creds()


def has_any_credentials() -> bool:
    if get_api_mode() == "vertex" and has_vertex_oauth_credentials():
        return True
    return bool(get_api_key())


_PROXY_CACHE: dict[str, Any] = {"ts": 0.0, "url": ""}
_COMMON_LOCAL_PROXY_PORTS = (7897, 7890, 10808, 10809, 2080, 7891, 1080)


def _is_local_proxy_reachable(proxy_url: str) -> bool:
    try:
        p = urllib.parse.urlparse(proxy_url)
        host = p.hostname or ""
        port = p.port
        if not host or not port:
            return False
        if host not in ("127.0.0.1", "localhost", "::1"):
            return True
        with socket.create_connection((host, int(port)), timeout=0.2):
            return True
    except OSError:
        return False


def resolve_gemini_proxy() -> str:
    """Resolve active VPN/HTTP proxy URL for Gemini API & gcloud calls (cached 15s)."""
    now = time.monotonic()
    if now - float(_PROXY_CACHE.get("ts") or 0.0) < 15.0:
        return str(_PROXY_CACHE.get("url") or "")

    chosen = ""
    explicit = os.environ.get("GEMINI_PROXY", "").strip()
    if explicit:
        if "://" not in explicit:
            explicit = "http://" + explicit
        if _is_local_proxy_reachable(explicit):
            chosen = explicit

    if not chosen:
        for env_k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            val = os.environ.get(env_k, "").strip()
            if val:
                if "://" not in val:
                    val = "http://" + val
                if _is_local_proxy_reachable(val):
                    chosen = val
                    break

    if not chosen:
        try:
            sys_p = urllib.request.getproxies()
            val = str(sys_p.get("https") or sys_p.get("http") or "").strip()
            if val:
                if "://" not in val:
                    val = "http://" + val
                if _is_local_proxy_reachable(val):
                    chosen = val
        except Exception:
            pass

    auto_flag = os.environ.get("GEMINI_PROXY_AUTO", "0").strip().lower() in ("1", "true", "yes", "on")
    if not chosen and auto_flag:
        for port in _COMMON_LOCAL_PROXY_PORTS:
            cand = f"http://127.0.0.1:{port}"
            if _is_local_proxy_reachable(cand):
                chosen = cand
                break

    _PROXY_CACHE["ts"] = now
    _PROXY_CACHE["url"] = chosen
    return chosen


def _fetch_gcloud_cli_token() -> tuple[str, str]:
    now = time.monotonic()
    cached_tok = str(_OAUTH_CACHE.get("gcloud_token") or "")
    if cached_tok and now < float(_OAUTH_CACHE.get("gcloud_expires_at") or 0.0):
        return cached_tok, ""
    gcloud_bin = resolve_gcloud_bin()
    if not gcloud_bin:
        return "", "未找到 gcloud CLI"
    try:
        sub_env = dict(os.environ)
        proxy_url = resolve_gemini_proxy()
        if proxy_url:
            sub_env["HTTPS_PROXY"] = proxy_url
            sub_env["HTTP_PROXY"] = proxy_url
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "env": sub_env,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 20.0,
        }
        if bot_env is not None:
            kwargs["creationflags"] = bot_env.subprocess_creationflags()
        proc = subprocess.run([gcloud_bin, "auth", "print-access-token"], **kwargs)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[:240]
            return "", f"gcloud auth print-access-token 失败: {err}"
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        tok = lines[-1] if lines else ""
        if len(tok) < 20:
            return "", "gcloud 返回的 access token 无效"
        _OAUTH_CACHE["gcloud_token"] = tok
        _OAUTH_CACHE["gcloud_expires_at"] = now + 2700.0  # cache 45 mins (tokens live 60 mins)
        return tok, ""
    except Exception as exc:
        return "", f"调用 gcloud 获取 token 失败: {exc}"


def _get_vertex_bearer_token() -> tuple[str, str, str]:
    """Return `(access_token, detected_project_id, error_msg)` using Service Account JSON, ADC, or gcloud CLI."""
    cred_path = get_vertex_credentials_path()
    adc_win = os.path.join(os.environ.get("APPDATA", ""), "gcloud", "application_default_credentials.json")
    adc_posix = os.path.expanduser("~/.config/gcloud/application_default_credentials.json")
    has_file_or_adc = (
        (bool(cred_path) and os.path.isfile(cred_path))
        or os.path.isfile(adc_win)
        or os.path.isfile(adc_posix)
    )

    if not has_file_or_adc:
        with _OAUTH_LOCK:
            tok, g_err = _fetch_gcloud_cli_token()
            if tok:
                return tok, get_vertex_project_id(), ""
            return "", "", g_err or "未检测到本地 ADC 或 gcloud 登录凭证"

    try:
        import google.auth  # type: ignore
        import google.auth.transport.requests  # type: ignore
        from google.oauth2 import service_account  # type: ignore
    except ImportError as exc:
        with _OAUTH_LOCK:
            tok, g_err = _fetch_gcloud_cli_token()
            if tok:
                return tok, get_vertex_project_id(), ""
        return "", "", f"缺少 google-auth 依赖 ({exc})，请运行 pip install google-auth requests"

    source_key = cred_path if (cred_path and os.path.isfile(cred_path)) else "__adc__"

    with _OAUTH_LOCK:
        creds = _OAUTH_CACHE.get("creds") if _OAUTH_CACHE.get("source") == source_key else None
        detected_proj = str(_OAUTH_CACHE.get("project_id") or "") if creds is not None else ""

        if creds is None:
            try:
                if source_key != "__adc__":
                    with open(source_key, "r", encoding="utf-8-sig") as fh:
                        info = json.load(fh)
                    if isinstance(info, dict) and info.get("type") == "service_account":
                        creds = service_account.Credentials.from_service_account_info(
                            info, scopes=list(_CLOUD_PLATFORM_SCOPES)
                        )
                        detected_proj = str(info.get("project_id") or "")
                    else:
                        creds, detected_proj = google.auth.load_credentials_from_file(
                            source_key, scopes=list(_CLOUD_PLATFORM_SCOPES)
                        )
                else:
                    creds, detected_proj = google.auth.default(scopes=list(_CLOUD_PLATFORM_SCOPES))
            except Exception as exc:
                tok, _ = _fetch_gcloud_cli_token()
                if tok:
                    return tok, get_vertex_project_id(), ""
                return "", "", f"加载 Vertex AI 凭证失败: {exc}"
            _OAUTH_CACHE["source"] = source_key
            _OAUTH_CACHE["creds"] = creds
            _OAUTH_CACHE["project_id"] = str(detected_proj or "")

        try:
            if not creds.valid or not creds.token:
                creds.refresh(google.auth.transport.requests.Request())
            token = str(creds.token or "").strip()
            if not token:
                return "", str(detected_proj or ""), "刷新 OAuth2 Token 失败（空 Token）"
            return token, str(detected_proj or ""), ""
        except Exception as exc:
            _OAUTH_CACHE["creds"] = None
            tok, _ = _fetch_gcloud_cli_token()
            if tok:
                return tok, get_vertex_project_id(), ""
            return "", str(detected_proj or ""), f"刷新 Vertex AI OAuth2 Token 失败: {exc}"


def get_backend_mode() -> str:
    raw = _reload_bot_env_value("LLM_BACKEND", "auto").strip().lower()
    if raw in ("gemini_api", "gemini", "api", "vertex"):
        return "gemini_api"
    if raw in ("agy", "antigravity", "acp"):
        return "agy"
    # auto: prefer gemini_api if key or vertex OAuth credentials are present
    return "gemini_api" if has_any_credentials() else "agy"


def should_use_gemini_api() -> bool:
    return get_backend_mode() == "gemini_api"


def get_api_mode() -> str:
    """Return 'vertex' (Vertex AI aiplatform.googleapis.com, spends $300 GCP credits) or 'aistudio'."""
    raw = _reload_bot_env_value("GEMINI_API_MODE", "vertex").strip().lower()
    if raw in ("aistudio", "ai_studio", "developer", "generativelanguage"):
        return "aistudio"
    return "vertex"


def get_base_url(api_mode: str | None = None) -> str:
    mode = (api_mode or get_api_mode()).strip().lower()
    raw = _reload_bot_env_value("GEMINI_API_BASE_URL", "").strip()
    if raw:
        # Ignore default AI Studio URL if user switched mode to vertex without editing base URL
        if mode == "vertex" and raw.rstrip("/") == DEFAULT_AISTUDIO_BASE_URL:
            return DEFAULT_VERTEX_BASE_URL
        if mode == "aistudio" and raw.rstrip("/") == DEFAULT_VERTEX_BASE_URL:
            return DEFAULT_AISTUDIO_BASE_URL
        return raw.rstrip("/")
    return DEFAULT_VERTEX_BASE_URL if mode == "vertex" else DEFAULT_AISTUDIO_BASE_URL


def get_primary_model() -> str:
    return _reload_bot_env_value("GEMINI_MODEL", DEFAULT_PRIMARY_MODEL) or DEFAULT_PRIMARY_MODEL


def get_fallback_model() -> str:
    return _reload_bot_env_value("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL) or DEFAULT_FALLBACK_MODEL


def get_timeout_secs(default: float = 90.0) -> float:
    raw = _reload_bot_env_value("GEMINI_TIMEOUT_SECS", "")
    if not raw:
        return default
    try:
        v = float(raw)
        return v if v > 0 else default
    except ValueError:
        return default


def safety_block_none_enabled() -> bool:
    raw = _reload_bot_env_value("GEMINI_SAFETY_BLOCK_NONE", "1").lower()
    return raw not in ("0", "false", "no", "off")


def web_search_env_enabled() -> bool:
    raw = _reload_bot_env_value("GEMINI_WEB_SEARCH", "1").lower()
    return raw not in ("0", "false", "no", "off")


def build_thinking_config(model: str, thought_level: str | None) -> dict[str, Any] | None:
    """Build model-appropriate `thinkingConfig` for Gemini REST v1beta."""
    lvl = str(thought_level or "").strip().lower()
    if not lvl:
        return None
    m = str(model or "").strip().lower()
    if m.startswith("models/"):
        m = m[7:]

    if m.startswith("gemini-4"):
        mapped = {
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "xhigh",
            "max": "xhigh",
        }.get(lvl, "medium")
        return {"thinkingLevel": mapped}

    if m.startswith("gemini-3"):
        mapped = {
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "high",
            "max": "high",
        }.get(lvl, "medium")
        return {"thinkingLevel": mapped}

    if m.startswith("gemini-2.5"):
        budgets = {
            "minimal": 0,
            "low": 1024,
            "medium": 4096,
            "high": 8192,
            "xhigh": 16384,
            "max": 16384,
        }
        budget = budgets.get(lvl)
        if budget is not None:
            if "pro" in m and budget == 0:
                budget = 1024
            return {"thinkingBudget": budget}

    return None


def _sanitize_json_schema(schema: Any) -> Any:
    """Strip JSON Schema meta-keywords unsupported by Gemini structured output."""
    if isinstance(schema, list):
        return [_sanitize_json_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    drop_keys = {
        "$schema",
        "$id",
        "$defs",
        "definitions",
        "additionalProperties",
        "title",
        "default",
        "examples",
    }
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in drop_keys:
            continue
        if k == "type" and isinstance(v, list):
            non_null = [t for t in v if t != "null"]
            out["type"] = non_null[0] if non_null else "string"
            if "null" in v:
                out["nullable"] = True
            continue
        out[k] = _sanitize_json_schema(v)
    return out


def _extract_response_text(resp: dict[str, Any]) -> tuple[str, str]:
    """Return `(visible_text, finish_reason)` skipping thought parts."""
    candidates = resp.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        fb = resp.get("promptFeedback") or {}
        block_reason = str(fb.get("blockReason") or "")
        return "", f"BLOCKED:{block_reason}" if block_reason else "NO_CANDIDATES"

    cand = candidates[0] if isinstance(candidates[0], dict) else {}
    finish_reason = str(cand.get("finishReason") or "STOP")
    content = cand.get("content") or {}
    parts = content.get("parts") or []
    visible_chunks: list[str] = []
    if isinstance(parts, list):
        for p in parts:
            if not isinstance(p, dict):
                continue
            if p.get("thought") is True:
                continue
            txt = p.get("text")
            if isinstance(txt, str) and txt:
                visible_chunks.append(txt)
    return "".join(visible_chunks), finish_reason


def normalize_usage(resp: dict[str, Any]) -> dict[str, int]:
    """Normalize Gemini `usageMetadata` to ACP camelCase usage fields."""
    um = resp.get("usageMetadata")
    if not isinstance(um, dict):
        return {}
    prompt_tok = int(um.get("promptTokenCount") or 0)
    cached_tok = int(um.get("cachedContentTokenCount") or 0)
    out_tok = int(um.get("candidatesTokenCount") or 0)
    thought_tok = int(um.get("thoughtsTokenCount") or 0)
    total_tok = int(um.get("totalTokenCount") or (prompt_tok + out_tok + thought_tok))
    non_cached_input = max(0, prompt_tok - cached_tok)
    return {
        "inputTokens": non_cached_input,
        "cachedReadTokens": cached_tok,
        "outputTokens": out_tok,
        "thoughtTokens": thought_tok,
        "totalTokens": total_tok,
        "promptTokenCount": prompt_tok,
    }


def _http_post_gemini(
    model: str,
    payload: dict[str, Any],
    api_key: str,
    base_url: str,
    timeout: float,
    api_mode: str = "vertex",
    bearer_token: str = "",
    project_id: str = "",
    location: str = DEFAULT_VERTEX_LOCATION,
) -> tuple[int, dict[str, Any] | None, str]:
    clean_model = str(model or "").strip()
    if clean_model.startswith("models/"):
        clean_model = clean_model[7:]
    quoted_model = urllib.parse.quote(clean_model, safe="-._")
    headers = {"Content-Type": "application/json; charset=utf-8"}

    if api_mode == "vertex":
        loc = (location or DEFAULT_VERTEX_LOCATION).strip()
        if bearer_token and project_id:
            host = base_url.rstrip("/")
            if loc != "global" and host == DEFAULT_VERTEX_BASE_URL:
                host = f"https://{loc}-aiplatform.googleapis.com"
            url = (
                f"{host}/v1/projects/{urllib.parse.quote(project_id, safe='-._')}"
                f"/locations/{urllib.parse.quote(loc, safe='-._')}"
                f"/publishers/google/models/{quoted_model}:generateContent"
            )
            headers["Authorization"] = f"Bearer {bearer_token}"
            headers["x-goog-user-project"] = project_id
        elif bearer_token and not project_id and not api_key:
            return 400, None, "Vertex AI OAuth 凭证已就绪，但未配置 VERTEX_PROJECT_ID（请在 bot.env 中填写你的 Google Cloud 项目 ID）"
        else:
            url = f"{base_url.rstrip('/')}/v1/publishers/google/models/{quoted_model}:generateContent"
            headers["x-goog-api-key"] = api_key
    else:
        url = f"{base_url.rstrip('/')}/v1beta/models/{quoted_model}:generateContent"
        headers["x-goog-api-key"] = api_key

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers=headers,
    )
    proxy_url = resolve_gemini_proxy()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        if proxy_url
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return int(resp.status), json.loads(raw), ""
            except ValueError as exc:
                return int(resp.status), None, f"Invalid JSON response: {exc}"
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        msg = err_body[:400] if err_body else str(exc)
        return int(exc.code), None, msg
    except urllib.error.URLError as exc:
        return 0, None, f"Network error: {exc.reason}"
    except TimeoutError:
        return 408, None, f"Request timed out after {timeout:.0f}s"
    except Exception as exc:
        return 0, None, f"{type(exc).__name__}: {exc}"


_MODEL_429_COOLDOWN_UNTIL: dict[str, float] = {}
_MODEL_429_COOLDOWN_SECS = 180.0


def generate_content(
    contents: list[dict[str, Any]],
    *,
    system_instruction: str = "",
    model: str | None = None,
    fallback_model: str | None = None,
    thought_level: str | None = None,
    enable_web_search: bool = False,
    response_mime_type: str = "",
    response_json_schema: dict[str, Any] | None = None,
    temperature: float | None = None,
    max_output_tokens: int | None = None,
    timeout: float | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Call Gemini API with automatic parameter downgrade and model fallback.

    Returns dict:
        {
            "ok": bool,
            "text": str,
            "model": str,
            "finish_reason": str,
            "usage": dict,
            "duration_ms": int,
            "error": str,
            "status_code": int,
        }
    """
    t0 = time.monotonic()
    import billing
    if api_key is None and billing.api_switch_pending():
        return {"ok": False, "text": "", "model": model or get_primary_model(), "usage": {},
                "duration_ms": 0, "finish_reason": "BUDGET", "status_code": 0,
                "error": "已暂停 API 请求，等待切换 agy"}
    api_mode = get_api_mode()
    key = (api_key if api_key is not None else get_api_key()).strip()
    bearer_token = ""
    project_id = get_vertex_project_id()
    location = get_vertex_location()

    # In vertex mode, prefer Service Account JSON / ADC OAuth2 Bearer when available (and no explicit api_key override)
    if api_mode == "vertex" and not api_key and has_vertex_oauth_credentials():
        tok, detected_proj, oauth_err = _get_vertex_bearer_token()
        if tok:
            bearer_token = tok
            if not project_id and detected_proj:
                project_id = detected_proj
        elif is_placeholder_key(key):
            return {
                "ok": False,
                "text": "",
                "model": model or get_primary_model(),
                "finish_reason": "OAUTH_ERROR",
                "usage": {},
                "duration_ms": 0,
                "error": oauth_err,
                "status_code": 401,
            }

    if not bearer_token and is_placeholder_key(key):
        return {
            "ok": False,
            "text": "",
            "model": model or get_primary_model(),
            "finish_reason": "NO_API_KEY",
            "usage": {},
            "duration_ms": 0,
            "error": "未配置 Vertex AI 服务账号 JSON 凭证或 GEMINI_API_KEY。请运行 0-输入Gemini_API_Key.bat 进行配置。",
            "status_code": 401,
        }

    base_url = get_base_url(api_mode)
    req_timeout = float(timeout) if timeout and timeout > 0 else get_timeout_secs()
    primary = (model or get_primary_model()).strip()
    fallback = (fallback_model if fallback_model is not None else get_fallback_model()).strip()

    model_chain = [primary]
    if fallback and fallback != primary:
        # If primary recently returned HTTP 429, skip straight to fallback for 3 mins
        # to avoid extra latency and keep fallback prefix cache warm, then auto-retry primary.
        if time.monotonic() < float(_MODEL_429_COOLDOWN_UNTIL.get(primary) or 0.0):
            model_chain = [fallback, primary]
        else:
            model_chain.append(fallback)

    last_err = ""
    last_code = 0

    for idx, cur_model in enumerate(model_chain):
        gen_cfg: dict[str, Any] = {}
        if temperature is not None:
            gen_cfg["temperature"] = float(temperature)
        if max_output_tokens is not None and int(max_output_tokens) > 0:
            gen_cfg["maxOutputTokens"] = int(max_output_tokens)
        if response_mime_type:
            gen_cfg["responseMimeType"] = response_mime_type
        if response_json_schema:
            gen_cfg["responseSchema"] = _sanitize_json_schema(response_json_schema)
        t_cfg = build_thinking_config(cur_model, thought_level)
        if t_cfg:
            gen_cfg["thinkingConfig"] = t_cfg

        payload: dict[str, Any] = {"contents": contents}
        if system_instruction and system_instruction.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        if gen_cfg:
            payload["generationConfig"] = gen_cfg
        if enable_web_search and web_search_env_enabled() and not response_mime_type:
            payload["tools"] = [{"google_search": {}}]
        if safety_block_none_enabled():
            payload["safetySettings"] = [
                {"category": cat, "threshold": "BLOCK_NONE"} for cat in _SAFETY_CATEGORIES
            ]

        code, data, err = _http_post_gemini(
            cur_model,
            payload,
            key,
            base_url,
            req_timeout,
            api_mode=api_mode,
            bearer_token=bearer_token,
            project_id=project_id,
            location=location,
        )

        # Auto-refresh Vertex OAuth2 token once on HTTP 401 (e.g., after PC sleep/wake)
        if code == 401 and api_mode == "vertex" and bearer_token and not api_key:
            with _OAUTH_LOCK:
                _OAUTH_CACHE["creds"] = None
                _OAUTH_CACHE["gcloud_token"] = ""
                _OAUTH_CACHE["gcloud_expires_at"] = 0.0
            fresh_tok, fresh_proj, _ = _get_vertex_bearer_token()
            if fresh_tok:
                bearer_token = fresh_tok
                if not project_id and fresh_proj:
                    project_id = fresh_proj
                code, data, err = _http_post_gemini(
                    cur_model,
                    payload,
                    key,
                    base_url,
                    req_timeout,
                    api_mode=api_mode,
                    bearer_token=bearer_token,
                    project_id=project_id,
                    location=location,
                )

        # Graceful HTTP 400 degradation for optional features (tools / thinkingConfig / responseSchema)
        if code == 400 and data is None:
            retry_payload = json.loads(json.dumps(payload))
            changed = False
            if "tools" in retry_payload:
                retry_payload.pop("tools", None)
                changed = True
            if "generationConfig" in retry_payload and "responseSchema" in retry_payload["generationConfig"]:
                retry_payload["generationConfig"].pop("responseSchema", None)
                changed = True
            if changed:
                code, data, err = _http_post_gemini(
                    cur_model,
                    retry_payload,
                    key,
                    base_url,
                    req_timeout,
                    api_mode=api_mode,
                    bearer_token=bearer_token,
                    project_id=project_id,
                    location=location,
                )
            if code == 400 and data is None and "generationConfig" in retry_payload:
                if "thinkingConfig" in retry_payload["generationConfig"]:
                    retry_payload["generationConfig"].pop("thinkingConfig", None)
                    code, data, err = _http_post_gemini(
                        cur_model,
                        retry_payload,
                        key,
                        base_url,
                        req_timeout,
                        api_mode=api_mode,
                        bearer_token=bearer_token,
                        project_id=project_id,
                        location=location,
                    )

        if code == 200 and isinstance(data, dict):
            text, finish_reason = _extract_response_text(data)
            blocked = finish_reason.startswith("BLOCKED:") or finish_reason in _BLOCKED_FINISH_REASONS
            error = ""
            if blocked:
                error = f"Gemini blocked the turn ({finish_reason})"
            elif not text.strip():
                error = f"Gemini returned no visible text ({finish_reason})"
            usage = normalize_usage(data)
            dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            return {
                "ok": not error,
                "text": "" if error else text,
                "model": cur_model,
                "finish_reason": finish_reason,
                "usage": usage,
                "duration_ms": dur_ms,
                "error": error,
                "status_code": 200,
            }

        last_code = code
        last_err = err
        if api_mode == "vertex" and api_key is None and billing.record_vertex_spend_cap(code, err):
            break
        if idx + 1 < len(model_chain) and (code in _RETRYABLE_HTTP_CODES or code == 0):
            if code == 429 and cur_model == primary:
                _MODEL_429_COOLDOWN_UNTIL[cur_model] = time.monotonic() + _MODEL_429_COOLDOWN_SECS
            sys.stderr.write(
                f"[gemini-api] model={cur_model} failed (HTTP {code}), "
                f"falling back to {model_chain[idx + 1]}: {err[:160]}\n"
            )
            sys.stderr.flush()
            continue
        break

    dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
    return {
        "ok": False,
        "text": "",
        "model": cur_model,
        "finish_reason": "ERROR",
        "usage": {},
        "duration_ms": dur_ms,
        "error": f"HTTP {last_code}: {last_err}" if last_code else last_err,
        "status_code": last_code,
    }


def _strip_json_fences(raw: str) -> str:
    s = str(raw or "").strip()
    m = re.match(r"^```(?:json)?\s*\n(.*?)\n```$", s, flags=re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return s


def generate_json(
    prompt: str,
    json_schema: dict[str, Any] | str | None = None,
    *,
    model: str | None = None,
    effort: str | None = None,
    max_output_tokens: int = 1536,
    temperature: float | None = 0.3,
    timeout: float = 90.0,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Call Gemini API expecting a JSON object response. Returns `(parsed_dict, meta)`."""
    schema_obj: dict[str, Any] | None = None
    schema_str = ""
    if isinstance(json_schema, dict):
        schema_obj = json_schema
        schema_str = json.dumps(json_schema, ensure_ascii=False)
    elif isinstance(json_schema, str) and json_schema.strip():
        schema_str = json_schema.strip()
        try:
            parsed_s = json.loads(schema_str)
            if isinstance(parsed_s, dict):
                schema_obj = parsed_s
        except ValueError:
            schema_obj = None

    use_model = (model or _reload_bot_env_value("MEMORY_MODEL", DEFAULT_FALLBACK_MODEL)).strip()
    is_lite = "lite" in use_model.lower()

    full_prompt = str(prompt or "")
    # Flash-Lite models can enter constrained-decoding repetition loops under large nested
    # responseSchema; pass the schema in prompt + responseMimeType="application/json" instead.
    if schema_str and (is_lite or "JSON" not in full_prompt[-200:].upper()):
        full_prompt = (
            f"{full_prompt}\n\n"
            "请严格只输出符合以下 JSON Schema 的单个 JSON 对象，不要包含 Markdown 代码块或任何额外解释：\n"
            f"{schema_str}"
        )

    eff_thought = "minimal" if is_lite else (effort or "low")
    res = generate_content(
        [{"role": "user", "parts": [{"text": full_prompt}]}],
        model=use_model,
        fallback_model="",
        thought_level=eff_thought,
        enable_web_search=False,
        response_mime_type="application/json",
        response_json_schema=None if is_lite else schema_obj,
        temperature=temperature,
        max_output_tokens=max_output_tokens,
        timeout=timeout,
    )
    if not res.get("ok"):
        return None, res

    cleaned = _strip_json_fences(res.get("text") or "")
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed, res
    except ValueError:
        # Fallback: extract outermost {...}
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(cleaned[start : end + 1])
                if isinstance(parsed, dict):
                    return parsed, res
            except ValueError:
                pass
    res["ok"] = False
    fin = str(res.get("finish_reason") or "unknown")
    res["error"] = f"JSON parse failed (finish_reason={fin}): {cleaned[:200]}"
    return None, res


_AGY_SUPPORTED_PREFIXES = (
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-pro-orchestrator",
    "claude-",
)
_AGY_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


def resolve_agy_cli_model(model: str | None = None, default: str = "gemini-4-hydrogen") -> str:
    """Map API-only Gemini model IDs (e.g. gemini-3.8-flash, gemini-3.5-flash-lite) to an `agy` CLI model.

    Antigravity CLI (`agy`) removed Gemini 3.x / 2.5 Flash models and rejects them with exit code 1.
    """
    override = _reload_bot_env_value("AGY_MEMORY_MODEL", "").strip()
    raw = str(model or "").strip()
    low = raw.lower()
    if low.startswith("models/"):
        raw = raw[7:]
        low = raw.lower()
    if any(low.startswith(p) for p in _AGY_SUPPORTED_PREFIXES):
        return raw
    if override and any(override.lower().startswith(p) for p in _AGY_SUPPORTED_PREFIXES):
        return override
    return default


def resolve_agy_cli_effort(effort: str | None = None, default: str = "low") -> str:
    """Normalize thinking effort to a value accepted by `agy --effort` (low|medium|high|xhigh|max)."""
    raw = str(effort or "").strip().lower()
    if raw == "minimal":
        return "low"
    if raw in _AGY_VALID_EFFORTS:
        return raw
    return default


def _parse_agy_stream_json_text(stdout: str) -> tuple[str, dict[str, Any], int]:
    """Extract `(reply_text, usage_dict, duration_ms)` from `agy --output-format stream-json` output."""
    text_parts: list[str] = []
    final_text = ""
    usage: dict[str, Any] = {}
    dur_ms = 0
    for ln in str(stdout or "").splitlines():
        s = ln.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        ev = str(obj.get("event") or obj.get("type") or "").strip().lower()
        if ev == "result" and isinstance(obj.get("result"), dict):
            res = obj["result"]
            if isinstance(res.get("usage"), dict):
                usage = res["usage"]
            if res.get("duration_seconds") is not None:
                try:
                    dur_ms = max(0, int(round(float(res["duration_seconds"]) * 1000.0)))
                except (TypeError, ValueError):
                    pass
            for key in ("response", "text", "content", "output"):
                v = res.get(key)
                if isinstance(v, str) and v.strip():
                    final_text = v.strip()
                    break
        elif ev in ("assistant", "message", "delta", "text"):
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, str) and content:
                text_parts.append(content)
            elif isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                        text_parts.append(blk["text"])
            elif isinstance(obj.get("text"), str) and obj.get("text"):
                text_parts.append(obj["text"])
    if not final_text and text_parts:
        final_text = "".join(text_parts).strip()
    return final_text, usage, dur_ms


def generate_text_auto(
    prompt: str,
    *,
    model: str = "gemini-3.5-flash-lite",
    agy_model: str = "gemini-4-hydrogen",
    thought_level: str = "low",
    response_mime_type: str = "",
    temperature: float | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Generate text using either Gemini API or local `agy` CLI according to `LLM_BACKEND`.

    Returns the same `{ok, text, model, usage, duration_ms, error, backend}` shape on both paths.
    """
    if should_use_gemini_api():
        res = generate_content(
            [{"role": "user", "parts": [{"text": str(prompt)}]}],
            model=model,
            fallback_model="",
            thought_level=thought_level,
            enable_web_search=False,
            response_mime_type=response_mime_type or None,
            temperature=temperature,
            timeout=timeout,
        )
        res["backend"] = "gemini_api"
        return res

    # Antigravity CLI (`agy`) path
    t0 = time.monotonic()
    resolved_model = resolve_agy_cli_model(agy_model)
    resolved_effort = resolve_agy_cli_effort(thought_level, default="low")
    agy_bin = bot_env.resolve_agy_bin() if bot_env is not None else "agy"
    ok_bin, checked_path, err_bin = (
        bot_env.check_agy_cli_available(explicit=agy_bin)
        if bot_env is not None
        else (True, agy_bin, "")
    )
    if not ok_bin:
        return {
            "ok": False,
            "text": "",
            "model": resolved_model,
            "usage": {},
            "duration_ms": 0,
            "error": err_bin or "agy CLI unavailable",
            "backend": "agy",
        }

    timeout_val = max(10.0, float(timeout or 30.0))
    print_secs = max(8, int(timeout_val - 4))
    cwd = os.path.join(_SCRIPT_DIR, "chat-sandbox")
    if not os.path.isdir(cwd):
        cwd = _SCRIPT_DIR
    cmd = [
        checked_path,
        "--model",
        resolved_model,
        "--effort",
        resolved_effort,
        "--sandbox",
        "--disable-slash-commands",
        "--print-timeout",
        f"{print_secs}s",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
    ]
    stdin_payload = json.dumps({"event": "user", "message": {"content": str(prompt)}}, ensure_ascii=False) + "\n"
    try:
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": bot_env.build_subprocess_env() if bot_env is not None else dict(os.environ),
            "input": stdin_payload,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout_val,
        }
        if bot_env is not None:
            kwargs["creationflags"] = bot_env.subprocess_creationflags()
        proc = subprocess.run(cmd, **kwargs)
        dur_ms = max(1, int(round((time.monotonic() - t0) * 1000.0)))
        reply_text, usage, parsed_dur = _parse_agy_stream_json_text(proc.stdout or "")
        if parsed_dur > 0:
            dur_ms = parsed_dur
        if proc.returncode != 0 or not reply_text:
            err = (proc.stderr or proc.stdout or f"agy exited with {proc.returncode}").strip()[:240]
            return {
                "ok": False,
                "text": "",
                "model": resolved_model,
                "usage": usage,
                "duration_ms": dur_ms,
                "error": err,
                "backend": "agy",
            }
        return {
            "ok": True,
            "text": reply_text,
            "model": resolved_model,
            "usage": usage,
            "duration_ms": dur_ms,
            "error": "",
            "backend": "agy",
        }
    except Exception as exc:
        dur_ms = max(1, int(round((time.monotonic() - t0) * 1000.0)))
        return {
            "ok": False,
            "text": "",
            "model": resolved_model,
            "usage": {},
            "duration_ms": dur_ms,
            "error": str(exc)[:240],
            "backend": "agy",
        }


def test_api_key(api_key: str | None = None, model: str | None = None) -> dict[str, Any]:
    """Send a minimal test prompt to verify API key or Vertex AI OAuth credentials."""
    target = (model or get_primary_model()).strip()
    return generate_content(
        [{"role": "user", "parts": [{"text": "Reply with OK only."}]}],
        model=target,
        fallback_model="",
        thought_level="low",
        enable_web_search=False,
        max_output_tokens=32,
        timeout=25.0,
        api_key=api_key,
    )
