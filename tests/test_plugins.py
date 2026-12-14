"""Comprehensive unit & integration test suite for the modular Plugin System.

Runs on Python 3.9+ stdlib only (`python3 -m unittest tests/test_plugins.py -v`).
Fully isolated via temporary directories and env vars — never mutates live `data/`.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import bot_permissions  # noqa: E402
import bot_plugins  # noqa: E402
import build_packages  # noqa: E402
import chat_history  # noqa: E402
import qq_actions  # noqa: E402
import user_memory  # noqa: E402
from webui import services as webui_services  # noqa: E402
from webui import stores as webui_stores  # noqa: E402


class _PluginTestBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="hajimi_plugin_test_")
        self._orig_env = {
            k: os.environ.get(k)
            for k in (
                "BOT_PLUGINS_FILE",
                "BOT_PLUGINS_DIR",
                "BOT_PERMISSIONS_FILE",
                "MEMORY_DB_PATH",
                "USER_MEMORY_ENABLED",
            )
        }
        self._orig_mem_enabled = user_memory.MEMORY_ENABLED
        self._orig_mem_db_path = user_memory.MEMORY_DB_PATH

        self.plugins_file = os.path.join(self._tmpdir, "bot_plugins.json")
        self.perms_file = os.path.join(self._tmpdir, "bot_permissions.json")
        self.mem_db = os.path.join(self._tmpdir, "memory.db")

        os.environ["BOT_PLUGINS_FILE"] = self.plugins_file
        os.environ.pop("BOT_PLUGINS_DIR", None)
        os.environ["BOT_PERMISSIONS_FILE"] = self.perms_file
        os.environ["MEMORY_DB_PATH"] = self.mem_db
        os.environ["USER_MEMORY_ENABLED"] = "1"
        user_memory.MEMORY_ENABLED = True
        user_memory.MEMORY_DB_PATH = self.mem_db

        bot_plugins.discover_plugins(force=True)
        bot_plugins.invalidate_cache()

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        user_memory.MEMORY_ENABLED = self._orig_mem_enabled
        user_memory.MEMORY_DB_PATH = self._orig_mem_db_path
        bot_plugins.discover_plugins(force=True)
        bot_plugins.invalidate_cache()
        shutil.rmtree(self._tmpdir, ignore_errors=True)


class TestPluginDiscoveryAndPersistence(_PluginTestBase):
    def test_builtin_plugins_discovered_cleanly(self):
        plugins = bot_plugins.list_plugins(force_discover=True)
        errors = bot_plugins.get_load_errors()
        self.assertEqual(errors, [])
        self.assertEqual(len(plugins), 22)
        ids = {p.id for p in plugins}
        for expected in (
            "ambient_listen",
            "quiet_sleep_hours",
            "soft_call_wakeup",
            "repeat_chain",
            "qq_actions",
            "memory_recall",
            "memory_continuity",
            "memory_extraction",
            "memory_sleep",
            "chat_history_lookup",
            "multimodal_vision",
            "web_search",
            "style_hygiene",
            "extended_group_context",
            "persona_fewshot_examples",
            "long_msg_forward",
            "ai_ignore_user",
            "hakimi_memes",
            "meme_collector",
            "bili_surf",
            "billing_guard",
            "owner_companion",
        ):
            self.assertIn(expected, ids)

    def test_hot_reload_persistence_and_presets(self):
        # Missing file falls back cleanly to defaults (all enabled)
        self.assertTrue(bot_plugins.is_enabled("qq_actions"))
        self.assertFalse(os.path.exists(self.plugins_file))

        # Apply ultra_lean preset
        cfg = bot_plugins.apply_preset("ultra_lean")
        self.assertTrue(os.path.exists(self.plugins_file))
        self.assertFalse(bot_plugins.is_enabled("qq_actions"))
        self.assertFalse(bot_plugins.is_enabled("ambient_listen"))
        self.assertFalse(bot_plugins.is_enabled("memory_extraction"))
        self.assertTrue(bot_plugins.is_enabled("long_msg_forward"))
        self.assertEqual(cfg["plugins"]["extended_group_context"]["settings"]["lean_count"], 8)

        # Simulate external process edit & verify hot-reload after invalidation/mtime change
        with open(self.plugins_file, "r", encoding="utf-8") as f:
            disk = json.load(f)
        disk["plugins"]["web_search"]["enabled"] = True
        with open(self.plugins_file, "w", encoding="utf-8") as f:
            json.dump(disk, f)
        bot_plugins.invalidate_cache()
        self.assertTrue(bot_plugins.is_enabled("web_search"))

        # Reset restores all built-ins enabled
        bot_plugins.reset_config()
        self.assertTrue(bot_plugins.is_enabled("qq_actions"))
        self.assertTrue(bot_plugins.is_enabled("ambient_listen"))

    def test_custom_dropin_plugin_hooks_and_error_isolation(self):
        custom_dir = os.path.join(self._tmpdir, "custom_plugins")
        os.makedirs(custom_dir, exist_ok=True)
        # Copy one built-in + add a custom plugin + add a broken plugin
        with open(os.path.join(custom_dir, "hello_ext.py"), "w", encoding="utf-8") as f:
            f.write(
                """
from bot_plugins import BotPlugin

class HelloExtPlugin(BotPlugin):
    id = "hello_ext"
    name = "测试自定义插件"
    category = "custom"
    default_enabled = True
    token_impact = {"level": "low", "per_turn_tokens": 50, "per_session_tokens": 20, "background_llm": False, "extra_turns": False, "summary": "测试"}
    settings_schema = ({"key": "tag", "label": "标签", "type": "str", "default": "HELLO"},)

    def get_system_prompt_fragment(self, settings):
        return "自定义系统规则：" + str(settings.get("tag", ""))

    def on_prompt_sections(self, ctx, settings):
        return ["[EXT:" + str(settings.get("tag", "")) + "]"]

    def on_response_postprocess(self, text, ctx, settings):
        return text + "!"

    def on_ws_inbound(self, event, ctx, settings):
        if event.get("raw_message") == "DROP_ME":
            return {"drop": True}
        return None

    def on_ws_outbound(self, payload, ctx, settings):
        if payload.get("params", {}).get("message") == "BLOCK_OUT":
            return {"drop": True}
        return None
"""
            )
        with open(os.path.join(custom_dir, "broken_ext.py"), "w", encoding="utf-8") as f:
            f.write("raise RuntimeError('intentional broken plugin')\n")
        with open(os.path.join(custom_dir, "crash_hook.py"), "w", encoding="utf-8") as f:
            f.write(
                """
from bot_plugins import BotPlugin

class CrashHookPlugin(BotPlugin):
    id = "crash_hook"
    name = "异常钩子插件"
    default_enabled = True
    def on_prompt_sections(self, ctx, settings):
        raise ValueError("boom")
    def on_response_postprocess(self, text, ctx, settings):
        raise ValueError("boom2")
"""
            )

        os.environ["BOT_PLUGINS_DIR"] = custom_dir
        discovered = bot_plugins.discover_plugins(force=True)
        self.assertIn("hello_ext", discovered)
        self.assertIn("crash_hook", discovered)
        errs = bot_plugins.get_load_errors()
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["file"], "broken_ext.py")

        # Hooks run when enabled (and crash_hook error is isolated!)
        sections = bot_plugins.run_prompt_hooks({"user_text": "hi"})
        self.assertEqual(sections, ["[EXT:HELLO]"])
        self.assertEqual(bot_plugins.run_response_hooks("ok", {}), "ok!")
        _, dropped_in = bot_plugins.run_ws_inbound_hooks({"raw_message": "DROP_ME"}, {})
        self.assertTrue(dropped_in)
        _, dropped_out = bot_plugins.run_ws_outbound_hooks({"params": {"message": "BLOCK_OUT"}}, {})
        self.assertTrue(dropped_out)

        # Sandbox GEMINI.md includes fragment ONLY while enabled
        compiled = bot_plugins.render_sandbox_gemini_md("# Core\n")
        self.assertIn("自定义系统规则：HELLO", compiled)

        # Turn OFF custom plugin -> zero hooks, zero system fragment!
        bot_plugins.update_plugin("hello_ext", enabled=False)
        self.assertEqual(bot_plugins.run_prompt_hooks({"user_text": "hi"}), [])
        self.assertEqual(bot_plugins.run_response_hooks("ok", {}), "ok")
        _, dropped_in2 = bot_plugins.run_ws_inbound_hooks({"raw_message": "DROP_ME"}, {})
        self.assertFalse(dropped_in2)
        compiled_off = bot_plugins.render_sandbox_gemini_md("# Core\n")
        self.assertNotIn("自定义系统规则", compiled_off)


class TestSandboxGeminiAndTokenBudget(_PluginTestBase):
    def test_sandbox_gemini_parity_and_ultra_lean_trimming(self):
        gemini_path = os.path.join(PROJECT_DIR, "workspace", "GEMINI.md")
        with open(gemini_path, "r", encoding="utf-8") as f:
            raw = f.read()

        # Default config preserves core GEMINI.md and appends enabled plugin fragments cleanly
        rendered_default = bot_plugins.render_sandbox_gemini_md(raw, bot_plugins.default_config())
        self.assertTrue(rendered_default.startswith(raw.rstrip("\n")))

        # Ultra-lean -> strips optional feature instructions & examples, preserves core safety
        bot_plugins.apply_preset("ultra_lean")
        trimmed = bot_plugins.render_sandbox_gemini_md(raw)
        self.assertLess(len(trimmed), len(raw))
        # Core security & multi-speaker lines MUST remain intact!
        self.assertIn("**群聊和普通用户私聊**", trimmed)
        self.assertIn("不读写本地文件、不执行命令", trimmed)
        self.assertIn("结合 `[群聊近期消息记录", trimmed)
        # Disabled plugin sections MUST be removed!
        self.assertNotIn("FOLLOW_REPEAT", trimmed)
        self.assertNotIn("[[QQ:history", trimmed)
        self.assertNotIn("## 八、示例", trimmed)
        self.assertNotIn("**QQ 动作权限", trimmed)

        # Token budget reflects substantial savings
        budget = bot_plugins.compute_token_budget(workspace_gemini_text=raw)
        self.assertGreater(budget["per_turn_saved_tokens"], 2000)
        self.assertEqual(budget["per_turn_save_pct"], 100)
        self.assertGreater(budget["sandbox_gemini_saved_tokens"], 400)
        self.assertEqual(budget["background_llm_active_count"], 0)
        self.assertEqual(budget["extra_turns_active_count"], 0)


class TestRuntimeTokenGating(_PluginTestBase):
    def test_permissions_and_qq_actions_zero_token_when_disabled(self):
        # Enabled: prompt block is non-empty and msg IDs enabled
        prompt_on = qq_actions.build_action_prompt_block(actor_role="member", group_id="1001", is_dm=False)
        self.assertGreater(len(prompt_on), 400)
        self.assertTrue(qq_actions.should_include_message_ids(actor_role="member", group_id="1001", is_dm=False))

        # Setting include_denied_list=False trims denied section while plugin ON
        bot_plugins.update_plugin("qq_actions", enabled=True, settings={"include_denied_list": False})
        prompt_no_denied = qq_actions.build_action_prompt_block(actor_role="member", group_id="1001", is_dm=False)
        self.assertNotIn("本轮已禁止的 QQ 动作", prompt_no_denied)
        self.assertLess(len(prompt_no_denied), len(prompt_on))

        # Disable qq_actions -> 0 chars prompt, permissions return plugin_disabled, directives stripped
        bot_plugins.update_plugin("qq_actions", enabled=False)
        self.assertEqual(
            qq_actions.build_action_prompt_block(actor_role="admin", group_id="1001", is_dm=False),
            "",
        )
        res = bot_permissions.check_permission("poke", actor_role="admin", group_id="1001", is_dm=False)
        self.assertFalse(res["allowed"])
        self.assertEqual(res["source"], "plugin_disabled")
        self.assertEqual(res["plugin_id"], "qq_actions")

        out = qq_actions.process_model_output(
            "你好 [[QQ:poke qq=12345]] [CQ:at,qq=12345] 世界",
            actor_role="admin",
            is_group=True,
            group_id="1001",
            dm_user_id="",
        )
        self.assertNotIn("[[QQ:", out["final_text"])
        self.assertNotIn("[CQ:", out["final_text"])
        self.assertEqual(out["executed"], [])
        self.assertFalse(out["any_action_executed"])

        # Also disable chat_history_lookup -> should_include_message_ids becomes False!
        bot_plugins.update_plugin("chat_history_lookup", enabled=False)
        self.assertFalse(
            qq_actions.should_include_message_ids(actor_role="admin", group_id="1001", is_dm=False)
        )
        self.assertEqual(chat_history.build_history_prompt_block(is_group=True), "")

    def test_memory_granular_plugin_gating(self):
        # Seed a memory message first while plugins are enabled
        user_memory.db.init_db(self.mem_db)
        r_on = user_memory.record_chat_message(
            chat_key="dm:90001",
            sender_uid="90001",
            sender_name="Tester",
            role="user",
            text="我喜欢喝冰美式咖啡，每天早上都喝",
            is_group=False,
            auto_consolidate=False,
            db_path=self.mem_db,
        )
        self.assertTrue(r_on.get("recorded"))

        # Turn off memory_extraction -> run_idle_flush(respect_plugin=True) skips cleanly
        bot_plugins.update_plugin("memory_extraction", enabled=False)
        flush_res = user_memory.run_idle_flush(db_path=self.mem_db, respect_plugin=True)
        self.assertTrue(flush_res.get("skipped"))
        self.assertEqual(flush_res.get("reason"), "plugin_disabled")

        # Turn off memory_recall & memory_continuity -> prompt blocks are completely empty
        bot_plugins.update_plugin("memory_recall", enabled=False)
        bot_plugins.update_plugin("memory_continuity", enabled=False)
        blocks = user_memory.build_prompt_memory_blocks(
            sender_id="90001",
            sender_name="Tester",
            query="咖啡",
            is_group=False,
            is_first_turn=True,
            db_path=self.mem_db,
        )
        self.assertEqual(blocks.get("continuity_block", ""), "")
        self.assertEqual(blocks.get("memory_block", ""), "")

        # With all 3 memory runtime plugins OFF -> record_chat_message short-circuits
        r_off = user_memory.record_chat_message(
            chat_key="dm:90001",
            sender_uid="90001",
            sender_name="Tester",
            role="user",
            text="不应写入",
            is_group=False,
            auto_consolidate=True,
            db_path=self.mem_db,
        )
        self.assertFalse(r_off.get("recorded"))
        self.assertEqual(r_off.get("reason"), "plugin_disabled")


class TestWebUIBackendAndPackaging(_PluginTestBase):
    def test_webui_store_and_cross_endpoint_fields(self):
        state = webui_stores.get_plugins_state(force=True)
        self.assertEqual(state["summary"]["total_count"], 22)
        self.assertEqual(len(state["presets"]), 4)
        self.assertEqual(state["active_preset"], "full_featured")

        # Permissions state exposes plugin_status
        perms = webui_stores.get_permissions_state()
        self.assertIn("plugin_status", perms)
        self.assertIn("poke", perms["plugin_status"])
        self.assertEqual(perms["plugin_status"]["poke"]["plugin_id"], "qq_actions")

        # Memories & persona & config expose plugin cross-fields
        mem = webui_stores.list_memories()
        self.assertIn("plugin_flags", mem)
        self.assertIn("memory_recall", mem["plugin_flags"])

        persona = webui_stores.get_persona()
        self.assertIn("sandbox_prompt", persona)
        self.assertGreater(persona["sandbox_prompt"]["workspace_tokens"], 1000)

        cfg = webui_stores.get_config()
        self.assertIn("plugin_flags", cfg)
        self.assertIn("repeat_chain", cfg["plugin_flags"])

        ov = webui_services.get_overview()
        self.assertIn("plugins_summary", ov)
        self.assertEqual(ov["plugins_summary"]["total_count"], 22)

    def test_packaging_allowlist_and_secret_audit(self):
        self.assertIn("bot_plugins.py", build_packages.CORE_PY_FILES)
        # Ensure zero forbidden personal strings in bot_plugins.py or plugins/*.py
        files_to_check = [os.path.join(PROJECT_DIR, "bot_plugins.py")]
        pdir = os.path.join(PROJECT_DIR, "plugins")
        for fn in os.listdir(pdir):
            if fn.endswith(".py") or fn.endswith(".md") or fn.endswith(".example"):
                files_to_check.append(os.path.join(pdir, fn))
        for fp in files_to_check:
            with open(fp, "r", encoding="utf-8") as f:
                content = f.read()
            for bad in build_packages.FORBIDDEN_STRINGS:
                self.assertNotIn(bad, content, "Forbidden string {!r} found in {}".format(bad, fp))


class TestAutonomousDmBlock(_PluginTestBase):
    def test_block_dm_scope_enforcement_and_safety(self):
        from plugins import ai_ignore_user as mod

        orig_file, orig_lock = mod.IGNORE_FILE, mod.IGNORE_LOCK
        orig_admin = os.environ.get("ADMIN_QQ_IDS")
        orig_bot = os.environ.get("BOT_QQ_ID")
        try:
            mod.IGNORE_FILE = os.path.join(self._tmpdir, "ai_ignored_users.json")
            mod.IGNORE_LOCK = os.path.join(self._tmpdir, "ai_ignored_users.lock")
            os.environ["ADMIN_QQ_IDS"] = "999999"
            os.environ["BOT_QQ_ID"] = "888888"
            mod.load_ignore_map(force=True)

            plugin = mod.AiIgnoreUserPlugin()
            settings = {s["key"]: s["default"] for s in plugin.settings_schema}

            # 1. AI blocks non-admin sender's DM using [[BLOCK_DM:...]] without repeating QQ
            out = plugin.on_response_postprocess(
                '别私聊烦我了喵 [[BLOCK_DM:mins=120 reason="私信骚扰"]]',
                {"is_dm": True, "is_group": False, "is_admin": False, "sender_id": "123456"},
                settings,
            )
            self.assertEqual(out, "别私聊烦我了喵")
            active = mod.load_ignore_map(force=True)
            self.assertIn("123456", active)
            self.assertEqual(active["123456"]["scope"], "dm")

            # 2. DM from 123456 is dropped (0 Token), while Group from 123456 STILL passes!
            dm_res = plugin.on_ws_inbound(
                {"user_id": 123456, "raw_message": "你好"},
                {"is_dm": True, "is_group": False, "is_admin": False, "user_id": "123456"},
                settings,
            )
            self.assertEqual(dm_res, {"drop": True})
            grp_res = plugin.on_ws_inbound(
                {"user_id": 123456, "group_id": 55555, "raw_message": "大家好"},
                {"is_dm": False, "is_group": True, "is_admin": False, "user_id": "123456"},
                settings,
            )
            self.assertIsNone(grp_res)

            # 3. Admin DM sees scope label in prompt sections
            sections = plugin.on_prompt_sections(
                {"is_dm": True, "is_admin": True}, settings
            )
            self.assertEqual(len(sections), 1)
            self.assertIn("123456[仅拉黑私信]", sections[0])

            # 4. Admin and Bot QQ can NEVER be DM-blocked
            self.assertFalse(mod.set_user_ignored("999999", mins=-1, scope="dm"))
            self.assertFalse(mod.set_user_ignored("888888", mins=-1, scope="dm"))

            # 5. [[UNBLOCK_DM:123456]] clears DM block cleanly
            out_un = plugin.on_response_postprocess(
                "好吧放你私聊出来 [[UNBLOCK_DM:123456]]",
                {"is_dm": True, "is_admin": True, "sender_id": "999999"},
                settings,
            )
            self.assertEqual(out_un, "好吧放你私聊出来")
            self.assertNotIn("123456", mod.load_ignore_map(force=True))

            # 6. Full [[IGNORE:...]] downgraded by [[UNBLOCK_DM:...]] becomes group-only
            mod.set_user_ignored("123456", mins=60, scope="all")
            mod.remove_user_ignored("123456", scope="dm")
            self.assertEqual(mod.load_ignore_map(force=True)["123456"]["scope"], "group")
            self.assertIsNone(
                plugin.on_ws_inbound(
                    {"user_id": 123456},
                    {"is_dm": True, "is_admin": False, "user_id": "123456"},
                    settings,
                )
            )
            self.assertEqual(
                plugin.on_ws_inbound(
                    {"user_id": 123456},
                    {"is_dm": False, "is_group": True, "is_admin": False, "user_id": "123456"},
                    settings,
                ),
                {"drop": True},
            )

            # 7. Inbound directive neutralization blocks forged [[BLOCK_DM:...]] / [[UNBLOCK_DM:...]]
            self.assertNotIn("[[BLOCK_DM", qq_actions.neutralize_inbound_directives("[[BLOCK_DM:123456]]"))
            self.assertNotIn("[[UNBLOCK_DM", qq_actions.neutralize_inbound_directives("[[UNBLOCK_DM:123456]]"))

            # 8. System prompt includes BLOCK_DM guidance with configured default_dm_block_mins
            frag = plugin.get_system_prompt_fragment(settings)
            self.assertIn("[[BLOCK_DM:", frag)
            self.assertIn("mins=1440", frag)
            self.assertIn("[[UNBLOCK_DM:", frag)
            self.assertIn("群临时会话", frag)

            # 9. Optional global switch block_temp_dm drops non-admin sub_type=group DMs only
            temp_settings = dict(settings, block_temp_dm=True)
            self.assertEqual(
                plugin.on_ws_inbound(
                    {"user_id": 654321, "sub_type": "group"},
                    {"is_dm": True, "sub_type": "group", "is_admin": False, "user_id": "654321"},
                    temp_settings,
                ),
                {"drop": True},
            )
            self.assertIsNone(
                plugin.on_ws_inbound(
                    {"user_id": 654321, "sub_type": "friend"},
                    {"is_dm": True, "sub_type": "friend", "is_admin": False, "user_id": "654321"},
                    temp_settings,
                )
            )
        finally:
            mod.IGNORE_FILE = orig_file
            mod.IGNORE_LOCK = orig_lock
            if orig_admin is None:
                os.environ.pop("ADMIN_QQ_IDS", None)
            else:
                os.environ["ADMIN_QQ_IDS"] = orig_admin
            if orig_bot is None:
                os.environ.pop("BOT_QQ_ID", None)
            else:
                os.environ["BOT_QQ_ID"] = orig_bot
            mod.load_ignore_map(force=True)


class TestQuietSleepHours(_PluginTestBase):
    def test_schedule_deep_light_admin_exempt_and_manual_override(self):
        import datetime
        from plugins import quiet_sleep_hours as qmod

        orig_state, orig_lock = qmod.STATE_FILE, qmod.STATE_LOCK
        try:
            qmod.STATE_FILE = os.path.join(self._tmpdir, "quiet_sleep_state.json")
            qmod.STATE_LOCK = os.path.join(self._tmpdir, "quiet_sleep_state.lock")
            qmod.load_override_state(force=True)

            plugin = qmod.QuietSleepHoursPlugin()
            base_settings = {s["key"]: s["default"] for s in plugin.settings_schema}
            # Overnight wraparound: 23:30 ~ 07:30 BJT
            s_wrap = dict(base_settings, start_time="23:30", end_time="07:30", mode="deep")

            ts_2345 = datetime.datetime(2026, 6, 10, 23, 45, tzinfo=qmod.TZ_CN).timestamp()
            ts_0300 = datetime.datetime(2026, 6, 11, 3, 0, tzinfo=qmod.TZ_CN).timestamp()
            ts_1200 = datetime.datetime(2026, 6, 11, 12, 0, tzinfo=qmod.TZ_CN).timestamp()

            # 1. Deep sleep drops non-admin group & DM during window, passes outside window
            ev_grp = {"user_id": 10001, "message": [{"type": "text", "data": {"text": "夜猫子聊天"}}]}
            ctx_grp = {"is_group": True, "is_dm": False, "is_admin": False, "user_id": "10001", "bot_qq_id": "888888"}
            self.assertEqual(plugin.on_ws_inbound(ev_grp, ctx_grp, s_wrap, now_ts=ts_2345), {"drop": True})
            self.assertEqual(plugin.on_ws_inbound(ev_grp, ctx_grp, s_wrap, now_ts=ts_0300), {"drop": True})
            self.assertIsNone(plugin.on_ws_inbound(ev_grp, ctx_grp, s_wrap, now_ts=ts_1200))

            # 2. Admin exempt passes even during deep sleep
            ctx_adm = {"is_group": False, "is_dm": True, "is_admin": True, "user_id": "999999"}
            self.assertIsNone(plugin.on_ws_inbound(ev_grp, ctx_adm, s_wrap, now_ts=ts_0300))

            # 3. Light sleep uses addressed_pass_pct (20%) vs ambient_pass_pct (5%)
            s_light = dict(s_wrap, mode="light", addressed_pass_pct=20, ambient_pass_pct=5)
            ev_at = {"user_id": 10001, "message": [{"type": "at", "data": {"qq": "888888"}}, {"type": "text", "data": {"text": "睡了吗"}}]}
            # Roll = 0.15 (15%) -> passes addressed (15 < 20), drops ambient (15 >= 5)
            self.assertIsNone(plugin.on_ws_inbound(ev_at, ctx_grp, s_light, now_ts=ts_0300, rand_fn=lambda: 0.15))
            self.assertEqual(plugin.on_ws_inbound(ev_grp, ctx_grp, s_light, now_ts=ts_0300, rand_fn=lambda: 0.15), {"drop": True})
            # Roll = 0.03 (3%) -> passes ambient (3 < 5)
            self.assertIsNone(plugin.on_ws_inbound(ev_grp, ctx_grp, s_light, now_ts=ts_0300, rand_fn=lambda: 0.03))
            # Roll = 0.50 (50%) -> drops addressed (50 >= 20)
            self.assertEqual(plugin.on_ws_inbound(ev_at, ctx_grp, s_light, now_ts=ts_0300, rand_fn=lambda: 0.50), {"drop": True})

            # 4. Manual sleep works even at 12:00 noon; manual wake overrides schedule at 03:00
            qmod.set_manual_sleep(60, now_ts=ts_1200)
            self.assertEqual(plugin.on_ws_inbound(ev_grp, ctx_grp, s_wrap, now_ts=ts_1200 + 60), {"drop": True})
            qmod.set_manual_wake(8.0, now_ts=ts_0300 - 60)
            self.assertIsNone(plugin.on_ws_inbound(ev_grp, ctx_grp, s_wrap, now_ts=ts_0300))
        finally:
            qmod.STATE_FILE = orig_state
            qmod.STATE_LOCK = orig_lock
            qmod.load_override_state(force=True)


class TestBillingAgyFailover(_PluginTestBase):
    def test_switch_agy_action_and_env_upsert(self):
        import billing
        import bot_env

        # 1. switch_agy is a valid over_budget_action
        self.assertIn("switch_agy", billing.VALID_ACTIONS)
        self.assertIn("switch_agy", billing.ACTION_LABELS)

        # 2. bot_env.upsert_env_key updates single key while preserving others
        tmp_env = os.path.join(self._tmpdir, "bot.env")
        with open(tmp_env, "w", encoding="utf-8") as f:
            f.write("# comment\nLLM_BACKEND=gemini_api\nOTHER_KEY=123\n")
        orig_val = os.environ.get("LLM_BACKEND")
        try:
            bot_env.upsert_env_key("LLM_BACKEND", "agy", path=tmp_env)
            with open(tmp_env, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("# comment", content)
            self.assertIn("LLM_BACKEND=agy", content)
            self.assertIn("OTHER_KEY=123", content)

            # 3. Windows GUI Antigravity.exe must never be treated as headless agy CLI
            if os.name == "nt":
                self.assertTrue(bot_env._is_windows_gui_antigravity(r"C:\Users\x\AppData\Local\Programs\antigravity\Antigravity.exe"))
                self.assertFalse(bot_env._is_windows_gui_antigravity(r"C:\Users\x\AppData\Local\agy\bin\agy.exe"))
        finally:
            if orig_val is None:
                os.environ.pop("LLM_BACKEND", None)
            else:
                os.environ["LLM_BACKEND"] = orig_val

    def test_audit_fixes_agy_model_mapping_pricing_deadlock_and_guards(self):
        import billing
        import bot_env
        import gemini_api_client
        import token_usage
        from unittest import mock

        # 1. API-only Flash/Lite models map cleanly to valid agy CLI models & efforts
        self.assertEqual(gemini_api_client.resolve_agy_cli_model("gemini-3.8-flash"), "gemini-4-hydrogen")
        self.assertEqual(gemini_api_client.resolve_agy_cli_model("gemini-3.5-flash-lite"), "gemini-4-hydrogen")
        self.assertEqual(gemini_api_client.resolve_agy_cli_model("gemini-4-neon"), "gemini-4-neon")
        self.assertEqual(gemini_api_client.resolve_agy_cli_effort("minimal"), "low")
        self.assertEqual(gemini_api_client.resolve_agy_cli_effort("medium"), "medium")

        # 2. Gemini 4 pricing + 2027-01-01 3.8-flash transition + $0 for agy subscription backend
        self.assertEqual(billing.resolve_model_pricing("gemini-4-carbon")["input"], 4.0)
        self.assertEqual(billing.resolve_model_pricing("gemini-4-argon")["output"], 20.0)
        self.assertEqual(billing.resolve_model_pricing("gemini-4-neon")["input"], 3.0)
        self.assertEqual(billing.resolve_model_pricing("gemini-3.8-flash", day_key="2026-12-02")["input"], 0.75)
        self.assertEqual(billing.resolve_model_pricing("gemini-3.8-flash", day_key="2027-01-01")["input"], 1.50)
        self.assertEqual(
            billing.calculate_cost_usd("gemini-4-neon", input_tokens=1_000_000, output_tokens=500_000, backend="agy"),
            0.0,
        )

        # 3. token_usage backend column + billing exclusion for agy subscription rows
        tmp_db = os.path.join(self._tmpdir, "tok_audit.db")
        token_usage.ensure_db(tmp_db)
        token_usage.record_usage(
            usage={"inputTokens": 1_000_000, "outputTokens": 0},
            session_key="qq:g:1001",
            source="chat",
            model="gemini-4-neon",
            backend="agy",
            db_path=tmp_db,
        )
        token_usage.record_usage(
            usage={"inputTokens": 1_000_000, "outputTokens": 0},
            session_key="qq:g:1001",
            source="chat",
            model="gemini-3.8-flash",
            backend="gemini_api",
            db_path=tmp_db,
        )
        # 4. evaluate_budget_guard: switch_agy + $300 credit cap (with daily/monthly/total=0) must NOT early-return!
        tmp_cfg = os.path.join(self._tmpdir, "billing_cfg.json")
        tmp_state = os.path.join(self._tmpdir, "billing_state.json")
        tmp_lock = os.path.join(self._tmpdir, "billing.lock")
        tmp_env = os.path.join(self._tmpdir, "bot_audit.env")
        with open(tmp_env, "w", encoding="utf-8") as f:
            f.write("LLM_BACKEND=gemini_api\nADMIN_QQ_IDS=10001\n")

        with mock.patch.object(billing, "BILLING_CONFIG_PATH", tmp_cfg), \
             mock.patch.object(billing, "BILLING_STATE_PATH", tmp_state), \
             mock.patch.object(billing, "BILLING_LOCK_PATH", tmp_lock), \
             mock.patch.object(bot_env, "ENV_FILE", tmp_env), \
             mock.patch.object(billing, "_trigger_bot_restart_async", return_value=None), \
             mock.patch.object(bot_env, "check_agy_cli_available", return_value=(True, "/fake/agy", "ok")):
            billing.save_config({
                "credit_total_usd": 1.0,
                "credit_initial_spent_usd": 0.5,
                "daily_budget_usd": 0.0,
                "monthly_budget_usd": 0.0,
                "total_budget_usd": 0.0,
                "over_budget_action": "switch_agy",
                "daily_report_enabled": False,
            })
            # agy row = $0, gemini-3.8-flash 1M input = $0.75 -> total $1.25 >= $1.00 credit cap!
            billing._GUARD_CACHE["ts"] = 0.0
            summary = billing.get_billing_summary(range_key="all", db_path=tmp_db)
            self.assertAlmostEqual(summary["all_time"]["usd"], 0.75, places=4)
            self.assertTrue(any("(agy 订阅)" in m["model"] and m["usd"] == 0.0 for m in summary["by_model"]))
            self.assertEqual(summary["agy_quota"]["window_5h"]["calls"], 1)
            self.assertEqual(summary["agy_quota"]["window_7d"]["total_tokens"], 1_000_000)
            self.assertTrue(summary["agy_quota"]["window_5h"]["next_release_secs"] > 0)

            verdict_api = billing.evaluate_budget_guard(is_admin=False, is_group=True, db_path=tmp_db)
            self.assertTrue(verdict_api["over_budget"])
            self.assertTrue(verdict_api["should_pause"])

            # 5. Scheduled auto-switch must NOT deadlock on BILLING_LOCK_PATH!
            billing._GUARD_CACHE["ts"] = 0.0
            with mock.patch.object(billing, "_get_spend_usd_cached", return_value=(0.75, 0.75, 0.75)):
                sent_msgs = []
                def fake_napcat(ep, payload, timeout=6.0):
                    sent_msgs.append((ep, payload))
                    return True, {}, ""
                with mock.patch.dict(os.environ, {"ADMIN_QQ_IDS": "10001"}):
                    res = billing.check_and_run_scheduled_tasks(fake_napcat)
            self.assertIn("auto_switch_agy", res["actions"])
            self.assertEqual(billing._current_backend_mode()[0], "agy")
            self.assertTrue(len(sent_msgs) >= 1)

            # Once on agy, evaluate_budget_guard must NOT pause messages
            verdict_agy = billing.evaluate_budget_guard(is_admin=False, is_group=True, db_path=tmp_db)
            self.assertFalse(verdict_agy["should_pause"])

        # 6. quiet_sleep_hours ignores non-message events & respects affect_dm=False in on_prompt_sections
        import plugins.quiet_sleep_hours as qmod
        qplug = qmod.QuietSleepHoursPlugin()
        self.assertIsNone(
            qplug.on_ws_inbound(
                {"post_type": "notice", "notice_type": "group_increase"},
                {"is_group": True, "is_dm": False, "is_admin": False, "user_id": "222"},
                {"mode": "deep", "start_time": "00:00", "end_time": "23:59"},
            )
        )
        self.assertEqual(
            qplug.on_prompt_sections(
                {"is_dm": True, "is_admin": False},
                {"inject_sleepy_prompt": True, "affect_dm": False, "start_time": "00:00", "end_time": "23:59"},
            ),
            [],
        )


class TestTalkativenessKnob(_PluginTestBase):
    def test_talkativeness_scaling_and_ambient_gate(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "ws_guard_talk_test", os.path.join(PROJECT_DIR, "onebot-ws-guard.py")
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # 0 = completely closed for unaddressed ambient turns
        f0 = mod.compute_talkativeness_factors(0)
        self.assertFalse(f0["enabled"])
        gate = mod.AmbientGate(base_gap=20.0, max_gap=300.0, max_per_hour=10, backoff=True)
        self.assertEqual(gate.allow("g:1", 1000.0, talkativeness=0), (False, "talkativeness_zero"))

        # 50 = exact 1.0x neutral multipliers
        f50 = mod.compute_talkativeness_factors(50)
        self.assertEqual(f50["gap_mult"], 1.0)
        self.assertEqual(f50["quota_mult"], 1.0)
        self.assertEqual(f50["conv_win_mult"], 1.0)
        self.assertFalse(f50["disable_backoff"])

        # 90 = shorter gap, higher quota, backoff disabled
        f90 = mod.compute_talkativeness_factors(90)
        self.assertLess(f90["gap_mult"], 0.5)
        self.assertGreater(f90["quota_mult"], 2.5)
        self.assertTrue(f90["disable_backoff"])

        # Verify gate gap scales down at 90 vs 20
        gate_hi = mod.AmbientGate(base_gap=40.0, max_gap=300.0, max_per_hour=10, backoff=True)
        self.assertEqual(gate_hi.allow("g:2", 1000.0, talkativeness=90)[0], True)
        # 18s later: blocked at talkativeness=20, allowed at talkativeness=90 (40 * 0.4 = 16s)
        self.assertEqual(gate_hi.allow("g:2", 1018.0, talkativeness=20)[0], False)
        self.assertEqual(gate_hi.allow("g:2", 1018.0, talkativeness=90)[0], True)

    def test_dm_busy_queue_coalescing(self):
        import asyncio
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "ws_guard_dm_coalesce_test", os.path.join(PROJECT_DIR, "onebot-ws-guard.py")
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        bridge = mod.GuardBridge()

        class _FakeWs:
            def __init__(self):
                self.closed = False
                self.sent = []

            async def send_text(self, text):
                self.sent.append(text)

        fake_ws = _FakeWs()
        bridge.client_ws = fake_ws

        ev1 = json.dumps({
            "post_type": "message",
            "message_type": "private",
            "user_id": 10001,
            "message_id": 101,
            "message": [{"type": "text", "data": {"text": "看过了"}}],
            "raw_message": "看过了",
        }, ensure_ascii=False)
        ev2 = json.dumps({
            "post_type": "message",
            "message_type": "private",
            "user_id": 10001,
            "message_id": 102,
            "message": [
                {"type": "text", "data": {"text": "有点难绷"}},
                {"type": "image", "data": {"file": "a.jpg", "url": "http://example.com/a.jpg"}},
            ],
            "raw_message": "有点难绷[CQ:image,file=a.jpg]",
        }, ensure_ascii=False)
        ev3 = json.dumps({
            "post_type": "message",
            "message_type": "private",
            "user_id": 10001,
            "message_id": 103,
            "message": [{"type": "text", "data": {"text": "哈哈哈"}}],
            "raw_message": "哈哈哈",
        }, ensure_ascii=False)

        # Single queued item returns unchanged
        raw_one, role_one = bridge._merge_queued_dm_items("dm:10001", [(ev1, "admin")])
        self.assertEqual(raw_one, ev1)
        self.assertEqual(role_one, "admin")

        # 3 queued DMs (including media) coalesce into 1 turn via drain_next
        bridge.priority_queues["dm:10001"].append((ev1, "admin"))
        bridge.priority_queues["dm:10001"].append((ev2, "member"))
        bridge.priority_queues["dm:10001"].append((ev3, "member"))

        asyncio.run(bridge.drain_next("dm:10001"))

        self.assertEqual(len(bridge.priority_queues["dm:10001"]), 0)
        self.assertEqual(len(fake_ws.sent), 1)
        merged = json.loads(fake_ws.sent[0])
        self.assertEqual(merged["message_id"], 103)
        self.assertEqual(bridge.active_turn_role.get("dm:10001"), "admin")
        texts = [
            s["data"]["text"]
            for s in merged["message"]
            if isinstance(s, dict) and s.get("type") == "text"
        ]
        images = [
            s for s in merged["message"] if isinstance(s, dict) and s.get("type") == "image"
        ]
        self.assertEqual("".join(texts), "看过了\n有点难绷\n哈哈哈")
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["data"]["file"], "a.jpg")
        self.assertIn("看过了\n有点难绷[CQ:image,file=a.jpg]\n哈哈哈", merged["raw_message"])


if __name__ == "__main__":
    unittest.main()
