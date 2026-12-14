"""API Billing, Budget Guard & Admin QQ Query Plugin.

Features:
1. Instant 0-Token Admin DM commands:
   - ``/账单`` / ``/花费`` / ``/余额`` / ``/计费`` -> sends live USD/CNY billing summary
   - ``/预算 2`` -> sets daily budget cap to $2.00 (``/预算 0`` removes daily cap)
   - ``/月预算 30`` -> sets monthly budget cap to $30.00 (``/月预算 0`` removes cap)
2. Budget Guard at ws-guard:
   - When daily or monthly budget is exceeded and ``over_budget_action`` is
     ``pause_group`` or ``pause_all``, drops matching non-admin messages at
     the gateway with 0 Token cost while keeping Admin DM responsive.
3. Natural Admin DM awareness:
   - Injects a compact live billing snapshot into Admin DM prompt sections so
     the owner can ask naturally ("今天花了多少钱？" / "300刀还剩多少？") and
     get accurate answers in character.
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

import billing  # noqa: E402
import bot_env  # noqa: E402,F401
import onebot_common  # noqa: E402
from bot_plugins import BotPlugin  # noqa: E402

_QUERY_CMD_RE = re.compile(r"^[/!！]?(?:账单|花费|余额|计费|日报|账单查询|费用查询)\s*$")
_DAILY_BUDGET_RE = re.compile(r"^[/!！]?(?:预算|日预算)\s+(\d+(?:\.\d+)?)\s*$")
_MONTHLY_BUDGET_RE = re.compile(r"^[/!！]?月预算\s+(\d+(?:\.\d+)?)\s*$")
_TOTAL_BUDGET_RE = re.compile(r"^[/!！]?总预算\s+(\d+(?:\.\d+)?)\s*$")
_BACKEND_STATUS_RE = re.compile(r"^[/!！]?(?:后端|模型来源|当前后端|后端状态)\s*$")
_SWITCH_AGY_RE = re.compile(r"^[/!！]?(?:切换agy|切agy|用agy|切换cli|切cli)\s*$", re.IGNORECASE)
_SWITCH_API_RE = re.compile(r"^[/!！]?(?:切换api|切api|用api|切换vertex|切vertex)\s*$", re.IGNORECASE)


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


def _napcat_post(endpoint: str, payload: Dict[str, Any], timeout: float = 5.0):
    base = os.environ.get("NAPCAT_HTTP_URL", "http://127.0.0.1:3000").rstrip("/")
    token = os.environ.get("NAPCAT_TOKEN", "")
    return onebot_common.napcat_api_post(base, token, endpoint, payload, timeout=timeout)


class BillingGuardPlugin(BotPlugin):
    id = "billing_guard"
    name = "API 计费与预算守卫"
    category = "monitoring"
    description = (
        "提供实时 API 成本统计、$300 试用金余额监控、超预算自动降级或暂停，"
        "以及管理员私聊快捷查账（/账单、/预算）和自然语言查费能力。"
    )
    default_enabled = True
    settings_schema = (
        {
            "key": "enable_admin_commands",
            "type": "bool",
            "label": "启用管理员私聊快捷指令",
            "default": True,
            "description": "管理员私聊发送 /账单、/余额、/预算 2 时直接 0 Token 秒回，不经过大模型。",
        },
        {
            "key": "inject_admin_context",
            "type": "bool",
            "label": "管理员私聊注入实时账单摘要",
            "default": True,
            "description": "让你在私聊里直接问「今天花了多少钱」「300刀还剩多少」时，AI 能准确回答。",
        },
        {
            "key": "enforce_budget_pause",
            "type": "bool",
            "label": "启用网关层超预算暂停保护",
            "default": True,
            "description": "当超额策略设为「暂停群聊」或「暂停全部」时，在网关直接拦截以做到 0 Token 止损。",
        },
    )

    def on_ws_inbound(
        self, event: Dict[str, Any], ctx: Dict[str, Any], settings: Dict[str, Any]
    ):
        if not isinstance(event, dict) or event.get("post_type") != "message":
            return None

        uid = str(ctx.get("user_id") or event.get("user_id") or "").strip()
        mtype = str(event.get("message_type") or "").strip()
        is_dm = bool(ctx.get("is_dm")) or mtype == "private"
        is_group = mtype == "group" or not is_dm
        is_admin = bool(ctx.get("is_admin")) or (uid in _admin_qq_ids())

        # 1. Admin DM instant 0-token billing commands
        if is_admin and is_dm and bool(settings.get("enable_admin_commands", True)):
            text = _extract_plain_text(event)
            if text:
                if _QUERY_CMD_RE.match(text):
                    def _bg_bill(target_uid: str):
                        try:
                            gmap = billing._fetch_group_map_via_napcat(_napcat_post)
                            report = billing.format_qq_billing_report(kind="summary", group_map=gmap)
                            _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": report})
                            sys.stderr.write(f"[billing] admin={target_uid} queried /账单 (0-token)\n")
                            sys.stderr.flush()
                        except Exception as exc:
                            sys.stderr.write(f"[billing] /账单 error: {exc}\n")
                            sys.stderr.flush()
                    threading.Thread(target=_bg_bill, args=(uid,), daemon=True).start()
                    return {"drop": True}

                m_day = _DAILY_BUDGET_RE.match(text)
                if m_day:
                    val = round(float(m_day.group(1)), 4)
                    def _bg_day(target_uid: str, v: float):
                        try:
                            cfg = billing.save_config({"daily_budget_usd": v})
                            msg = (
                                f"✅ 已设置每日 API 预算上限为 {billing.format_usd(v)}"
                                f"（约 {billing.format_cny(v * cfg['usd_to_cny'])}），"
                                f"超额策略：{billing.ACTION_LABELS.get(cfg['over_budget_action'], cfg['over_budget_action'])}"
                                if v > 0
                                else "✅ 已取消每日 API 预算上限"
                            )
                            _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": msg})
                        except Exception as exc:
                            sys.stderr.write(f"[billing] /预算 error: {exc}\n")
                            sys.stderr.flush()
                    threading.Thread(target=_bg_day, args=(uid, val), daemon=True).start()
                    return {"drop": True}

                m_mon = _MONTHLY_BUDGET_RE.match(text)
                if m_mon:
                    val = round(float(m_mon.group(1)), 4)
                    def _bg_mon(target_uid: str, v: float):
                        try:
                            cfg = billing.save_config({"monthly_budget_usd": v})
                            msg = (
                                f"✅ 已设置每月 API 预算上限为 {billing.format_usd(v)}"
                                f"（约 {billing.format_cny(v * cfg['usd_to_cny'])}），"
                                f"超额策略：{billing.ACTION_LABELS.get(cfg['over_budget_action'], cfg['over_budget_action'])}"
                                if v > 0
                                else "✅ 已取消每月 API 预算上限"
                            )
                            _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": msg})
                        except Exception as exc:
                            sys.stderr.write(f"[billing] /月预算 error: {exc}\n")
                            sys.stderr.flush()
                    threading.Thread(target=_bg_mon, args=(uid, val), daemon=True).start()
                    return {"drop": True}

                m_tot = _TOTAL_BUDGET_RE.match(text)
                if m_tot:
                    val = round(float(m_tot.group(1)), 4)
                    def _bg_tot(target_uid: str, v: float):
                        try:
                            cfg = billing.save_config({"total_budget_usd": v})
                            msg = (
                                f"✅ 已设置累计总 API 预算上限为 {billing.format_usd(v)}"
                                f"（约 {billing.format_cny(v * cfg['usd_to_cny'])}），"
                                f"超额策略：{billing.ACTION_LABELS.get(cfg['over_budget_action'], cfg['over_budget_action'])}"
                                if v > 0
                                else "✅ 已取消累计总 API 预算上限"
                            )
                            _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": msg})
                        except Exception as exc:
                            sys.stderr.write(f"[billing] /总预算 error: {exc}\n")
                            sys.stderr.flush()
                    threading.Thread(target=_bg_tot, args=(uid, val), daemon=True).start()
                    return {"drop": True}

                if _BACKEND_STATUS_RE.match(text):
                    def _bg_backend(target_uid: str):
                        try:
                            info = billing.get_backend_info()
                            cfg = billing.load_config()
                            agy_st = f"已就绪（{info['agy_path']}）" if info.get("agy_available") else f"未就绪：{info.get('agy_reason')}"
                            auto_on = "已开启" if cfg.get("over_budget_action") == "switch_agy" else f"未开启（当前超额策略：{billing.ACTION_LABELS.get(cfg.get('over_budget_action'), cfg.get('over_budget_action'))}）"
                            cap = billing.cumulative_switch_limit(cfg)
                            label = f"累计达 {billing.format_usd(cap)}" if cap else "达到预算"
                            msg = (
                                f"🤖 当前模型来源：{info.get('backend_label')}\n"
                                f"• 本地 agy CLI：{agy_st}\n"
                                f"• {label} 自动切换 agy：{auto_on}\n"
                                "💡 快捷指令：/切换agy（切本地 CLI）｜/切换api（切 Gemini/Vertex API）"
                            )
                            _napcat_post("/send_private_msg", {"user_id": int(target_uid), "message": msg})
                        except Exception as exc:
                            sys.stderr.write(f"[billing] /后端 error: {exc}\n")
                            sys.stderr.flush()
                    threading.Thread(target=_bg_backend, args=(uid,), daemon=True).start()
                    return {"drop": True}

                if _SWITCH_AGY_RE.match(text):
                    def _bg_sw_agy(target_uid: str):
                        try:
                            res = billing.switch_llm_backend(
                                "agy",
                                reason="管理员私聊指令 /切换agy",
                                napcat_call=_napcat_post,
                                trigger_restart=True,
                            )
                            if not res.get("ok"):
                                _napcat_post(
                                    "/send_private_msg",
                                    {"user_id": int(target_uid), "message": f"❌ 切换 agy CLI 失败：{res.get('error')}"},
                                )
                        except Exception as exc:
                            sys.stderr.write(f"[billing] /切换agy error: {exc}\n")
                            sys.stderr.flush()
                    threading.Thread(target=_bg_sw_agy, args=(uid,), daemon=True).start()
                    return {"drop": True}

                if _SWITCH_API_RE.match(text):
                    def _bg_sw_api(target_uid: str):
                        try:
                            res = billing.switch_llm_backend(
                                "gemini_api",
                                reason="管理员私聊指令 /切换api",
                                napcat_call=_napcat_post,
                                trigger_restart=True,
                            )
                            if not res.get("ok"):
                                _napcat_post(
                                    "/send_private_msg",
                                    {"user_id": int(target_uid), "message": f"❌ 切回 Gemini API 失败：{res.get('error')}"},
                                )
                        except Exception as exc:
                            sys.stderr.write(f"[billing] /切换api error: {exc}\n")
                            sys.stderr.flush()
                    threading.Thread(target=_bg_sw_api, args=(uid,), daemon=True).start()
                    return {"drop": True}

        # 2. Enforce budget pause for non-admin messages at gateway (0 Token)
        if not is_admin and bool(settings.get("enforce_budget_pause", True)):
            verdict = billing.evaluate_budget_guard(is_admin=False, is_group=is_group)
            if verdict.get("should_pause"):
                sys.stderr.write(
                    f"[billing] budget pause dropped msg from qq={uid} "
                    f"type={mtype} reason={verdict.get('reason')}\n"
                )
                sys.stderr.flush()
                return {"drop": True}

        return None

    def on_prompt_sections(
        self, ctx: Dict[str, Any], settings: Dict[str, Any]
    ) -> List[str]:
        if not bool(settings.get("inject_admin_context", True)):
            return []
        if not (ctx.get("is_dm") and ctx.get("is_admin")):
            return []

        try:
            data = billing.get_billing_summary(range_key="today")
            t = data["today"]
            m = data["month"]
            cr = data["credit"]
            b = data["budget"]
            top_chats = "、".join(
                f"{c['name']}({billing.format_usd(c['usd'])})" for c in data["by_chat"][:3]
            ) or "暂无"
            budget_str = "未设上限"
            if b["daily_budget_usd"] > 0 or b["monthly_budget_usd"] > 0 or b.get("total_budget_usd", 0) > 0:
                parts = []
                if b["daily_budget_usd"] > 0:
                    parts.append(f"日上限{billing.format_usd(b['daily_budget_usd'])}({b['daily_used_pct']:.0f}%)")
                if b["monthly_budget_usd"] > 0:
                    parts.append(f"月上限{billing.format_usd(b['monthly_budget_usd'])}({b['monthly_used_pct']:.0f}%)")
                if b.get("total_budget_usd", 0) > 0:
                    parts.append(f"总上限{billing.format_usd(b['total_budget_usd'])}({b['total_used_pct']:.0f}%)")
                budget_str = "/".join(parts) + (f"[已触发:{b['over_budget_action_label']}]" if b["is_over_budget"] else "[正常]")
            return [
                f"[实时 API 账单快照（仅管理员私聊可见，回答花费/余额问题时以此为准）]\n"
                f"今日花费：{billing.format_usd(t['usd'])}（约{billing.format_cny(t['cny'])}，{t['calls']}次调用）｜"
                f"本月累计：{billing.format_usd(m['usd'])}（约{billing.format_cny(m['cny'])}）｜"
                f"$300试用金剩余：{billing.format_usd(cr['remaining_usd'])}（约{billing.format_cny(cr['remaining_cny'])}，已用{cr['used_pct']:.1f}%，{cr['expires_at']}到期）\n"
                f"预算状态：{budget_str}｜今日开销前几名：{top_chats}"
            ]
        except Exception:
            return []
