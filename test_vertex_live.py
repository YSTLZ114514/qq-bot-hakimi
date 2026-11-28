#!/usr/bin/env python3
"""Live connectivity check for Vertex AI / Gemini API models."""

from __future__ import annotations

import os
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import gemini_api_client as g  # noqa: E402


def main() -> int:
    print(
        f"API 模式: {g.get_api_mode()} | 项目ID: {g.get_vertex_project_id()} | "
        f"区域: {g.get_vertex_location()} | ADC就绪: {g.has_vertex_oauth_credentials()}"
    )
    all_ok = True
    for label, m in (("主模型", g.get_primary_model()), ("备用模型", g.get_fallback_model())):
        if not m:
            continue
        r = g.test_api_key(api_key=None, model=m)
        if r.get("ok"):
            print(
                f"  [OK] {label} ({m}) 连通成功！耗时 {r.get('duration_ms', 0)}ms，"
                f"回复：{r.get('text', '').strip()[:40]!r}"
            )
        else:
            all_ok = False
            print(f"  [FAIL] {label} ({m}) 失败：{r.get('error', '')}")
    if all_ok:
        print("\n全部测试通过！现在确保 OneBot v11 协议端已启动，然后双击「2-启动机器人(后台).bat」即可上线！")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
