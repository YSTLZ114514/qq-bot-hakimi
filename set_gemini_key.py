#!/usr/bin/env python3
"""Interactive helper to configure Vertex AI Service Account JSON / ADC or Gemini API Key and test live connectivity."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bot_env  # noqa: E402
import gemini_api_client  # noqa: E402


def _mask(key: str) -> str:
    s = str(key or "").strip()
    if len(s) <= 8:
        return "****" if s else "(未设置)"
    return f"{s[:6]}...{s[-4:]}"


def _update_bot_env(env_path: str, updates: dict[str, str]) -> None:
    lines: list[str] = []
    if os.path.isfile(env_path):
        with open(env_path, "r", encoding="utf-8-sig") as fh:
            lines = fh.read().splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    key_re = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
    for ln in lines:
        m = key_re.match(ln)
        if m and m.group(1) in remaining:
            k = m.group(1)
            new_lines.append(f"{k}={bot_env.format_env_value(remaining.pop(k))}")
        else:
            new_lines.append(ln)

    if remaining:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        for k, v in remaining.items():
            new_lines.append(f"{k}={bot_env.format_env_value(v)}")

    bot_env.atomic_write_text(env_path, "\n".join(new_lines) + "\n")


def main() -> int:
    env_path = os.path.join(_SCRIPT_DIR, "bot.env")
    cur = bot_env.parse_file(env_path) if os.path.isfile(env_path) else {}
    cur_key = cur.get("GEMINI_API_KEY", "").strip()
    api_mode = cur.get("GEMINI_API_MODE", "vertex").strip() or "vertex"
    proj_id = cur.get("VERTEX_PROJECT_ID", "").strip()
    cred_path = gemini_api_client.get_vertex_credentials_path()
    primary = cur.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback = cur.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

    print("============================================================")
    print("  QQ 机器人「哈基米」· Vertex AI / Gemini 凭证配置与测试")
    print("============================================================")
    print(f"配置文件   : {env_path}")
    print(f"当前渠道   : {api_mode} ({'Vertex AI · 消耗 $300 赠金' if api_mode == 'vertex' else 'AI Studio · 预付款/免费层'})")
    print(f"GCP 项目ID : {proj_id or '(自动检测)'}")
    print(f"JSON 凭证  : {cred_path if (cred_path and os.path.isfile(cred_path)) else '(未配置)'}")
    print(f"API Key    : {_mask(cur_key)}")
    print(f"主模型     : {primary}")
    print(f"备用模型   : {fallback}")
    print("")
    print("支持两种输入方式（直接把文件拖进窗口，或粘贴文本后回车）：")
    print("  1. 【推荐·花$300赠金】拖入从 Google Cloud 下载的「服务账号 JSON 密钥文件」")
    print("  2. 【备用】直接粘贴 Gemini / Vertex API Key")
    print("  3. 直接回车：保留当前凭证（或使用本机 ADC）并直接测试连通性")
    print("")

    try:
        entered = input("拖入 JSON 文件路径 / 粘贴 Key > ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。")
        return 1

    if entered:
        # Remove accidental surrounding quotes (Windows drag-and-drop often wraps paths in quotes)
        if len(entered) >= 2 and entered[0] == entered[-1] and entered[0] in ("'", '"'):
            entered = entered[1:-1].strip()
        # Handle PowerShell '& ' prefix if dragged in PS
        if entered.startswith("& "):
            entered = entered[2:].strip().strip("'\"")

        if os.path.isfile(entered) and entered.lower().endswith(".json"):
            try:
                with open(entered, "r", encoding="utf-8-sig") as fh:
                    info = json.load(fh)
                if not isinstance(info, dict):
                    raise ValueError("JSON 内容不是对象")
            except Exception as exc:
                print(f"\n[FAIL] 读取 JSON 凭证文件失败：{exc}")
                return 1

            dest_dir = os.path.join(_SCRIPT_DIR, "data")
            os.makedirs(dest_dir, exist_ok=True)
            dest_path = os.path.join(dest_dir, "vertex-sa.json")
            if os.path.abspath(entered) != os.path.abspath(dest_path):
                shutil.copy2(entered, dest_path)

            detected_proj = str(info.get("project_id") or info.get("quota_project_id") or proj_id or "").strip()
            updates = {
                "LLM_BACKEND": "gemini_api",
                "GEMINI_API_MODE": "vertex",
                "GEMINI_API_BASE_URL": "https://aiplatform.googleapis.com",
                "VERTEX_CREDENTIALS_JSON": "data/vertex-sa.json",
            }
            if detected_proj:
                updates["VERTEX_PROJECT_ID"] = detected_proj
            _update_bot_env(env_path, updates)
            for k, v in updates.items():
                os.environ[k] = v
            gemini_api_client._OAUTH_CACHE["creds"] = None
            print(f"\n[OK] 已保存服务账号 JSON 凭证到 {dest_path}（项目: {detected_proj or '默认'}）")
        else:
            # Distinguish AI Studio API Key (AIza...) vs Vertex AI Express API Key (AQ....)
            is_aistudio_default = entered.startswith("AIza")
            print("\n请选择该 API Key 对应的渠道：")
            print(f"  1. Google AI Studio (generativelanguage.googleapis.com){' [默认]' if is_aistudio_default else ''}")
            print(f"  2. Vertex AI Express (aiplatform.googleapis.com){' [默认]' if not is_aistudio_default else ''}")
            try:
                mode_ans = input("请输入 1 或 2（直接回车使用默认）> ").strip()
            except (EOFError, KeyboardInterrupt):
                mode_ans = ""
            if mode_ans == "2" or (not mode_ans and not is_aistudio_default):
                chosen_mode = "vertex"
                chosen_base = "https://aiplatform.googleapis.com"
            else:
                chosen_mode = "aistudio"
                chosen_base = "https://generativelanguage.googleapis.com"

            updates = {
                "LLM_BACKEND": "gemini_api",
                "GEMINI_API_MODE": chosen_mode,
                "GEMINI_API_BASE_URL": chosen_base,
                "GEMINI_API_KEY": entered,
            }
            if chosen_mode == "aistudio":
                updates["VERTEX_CREDENTIALS_JSON"] = ""
            _update_bot_env(env_path, updates)
            for k, v in updates.items():
                os.environ[k] = v
            gemini_api_client._OAUTH_CACHE["creds"] = None
            print(f"\n[OK] 已保存 GEMINI_API_KEY ({_mask(entered)}) 到 bot.env（渠道: {chosen_mode}）")

    if not gemini_api_client.has_any_credentials():
        print("\n[!] 尚未检测到可用的服务账号 JSON、本机 ADC 或 API Key。")
        return 1

    print("\n正在测试主模型与备用模型连通性...")
    all_ok = True
    for label, mdl in (("主模型", primary), ("备用模型", fallback)):
        if not mdl:
            continue
        res = gemini_api_client.test_api_key(api_key=None, model=mdl)
        if res.get("ok"):
            print(
                f"  [OK] {label} ({mdl}) 连通成功！耗时 {res.get('duration_ms', 0)}ms，"
                f"回复：{res.get('text', '').strip()[:40]!r}"
            )
        else:
            all_ok = False
            print(f"  [FAIL] {label} ({mdl}) 测试失败：{res.get('error', '')}")

    print("")
    if all_ok:
        print("全部测试通过！现在你可以：")
        print("  1. 确保 OneBot v11 协议端（NapCat / SnowLuma）已启动并登录 QQ")
        print("  2. 双击「2-启动机器人(后台).bat」或「一键启动全部.bat」启动机器人并打开 Web 控制台")
    else:
        print("有模型测试未通过：请检查代理是否开启、服务账号是否已授予「Vertex AI User / Agent Platform User」角色。")
    return 0 if all_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
