"""Billing cutover tests use temporary files, a fake clock boundary and no real restart."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import billing
import bot_env
import bot_plugins
import gemini_api_client as api
import gemini_acp_backend as acp


class TestCreditCutover(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LLM_BACKEND='gemini_api', CC_SESSION_KEY='qq:g:123'))
        self.enterContext(patch.object(bot_env, 'ENV_FILE', str(folder / 'bot.env')))
        Path(bot_env.ENV_FILE).write_text('LLM_BACKEND=gemini_api\n', encoding='utf8')
        self.enterContext(patch.multiple(billing, BILLING_LOCK_PATH=str(folder / 'lock'),
            BILLING_CONFIG_PATH=str(folder / 'cfg.json'), BILLING_STATE_PATH=str(folder / 'state.json'),
            _CFG_CACHE={'data': None, 'mtime': None}, _GUARD_CACHE={'ts': 0}))
        self.enterContext(patch.object(bot_plugins, 'is_enabled', return_value=True))
        self.available = self.enterContext(patch.object(bot_env, 'check_agy_cli_available', return_value=(True, 'fake', '')))
        self.restart = self.enterContext(patch.object(billing, '_trigger_bot_restart_async'))
        self.spend = self.enterContext(patch.object(billing, '_get_spend_usd_cached', return_value=(0, 0, 279.99)))
        billing.save_config(dict(credit_total_usd=300, total_budget_usd=280, daily_report_enabled=False,
                                 credit_initial_spent_usd=0, over_budget_action='switch_agy'))
        self.tick = lambda: billing.check_and_run_scheduled_tasks(Mock(return_value=(True, {}, '')))['actions']

    def test_exact_cutover_and_manual_reentry(self):
        self.assertEqual(billing.cumulative_switch_limit(billing.load_config()), 280)
        self.assertFalse(billing.api_switch_pending())
        self.tick()
        self.restart.assert_not_called()
        self.spend.return_value = (0, 0, 280)
        self.assertTrue(billing.api_switch_pending())
        self.assertIn('auto_switch_agy', self.tick())
        self.assertEqual(billing._current_backend_mode()[0], 'agy')
        self.tick()
        self.restart.assert_called_once()
        billing.switch_llm_backend('gemini_api', trigger_restart=False)
        self.assertIn('auto_switch_agy', self.tick())

    def test_failed_switch_blocks_background_and_retries(self):
        self.spend.return_value = (0, 0, 280)
        self.available.return_value = (False, '', 'unavailable')
        self.assertIn('auto_switch_agy_failed', self.tick())
        with patch.object(api, '_http_post_gemini') as post:
            self.assertEqual(api.generate_content([])['finish_reason'], 'BUDGET')
            post.assert_not_called()
        self.assertNotIn('auto_switch_agy_failed', self.tick())
        state = billing._load_state()
        state['auto_switch_attempt_ts'] -= 301
        billing._save_state(state)
        self.available.return_value = (True, 'fake', '')
        self.assertIn('auto_switch_agy', self.tick())

    def test_expiry_and_provider_failure(self):
        self.assertFalse(billing.record_vertex_spend_cap(403, 'permission denied'))
        self.assertFalse(billing.record_vertex_spend_cap(429, 'Spend cap breached'))
        self.assertTrue(billing.record_vertex_spend_cap(403, 'Spend cap breached'))
        self.assertTrue(billing.api_switch_pending())
        self.assertIn('auto_switch_agy', self.tick())
        billing.switch_llm_backend('gemini_api', trigger_restart=False)
        self.assertFalse(billing.api_switch_pending())
        billing.save_config({'credit_expires_at': '2000-01-01'})
        self.assertTrue(billing.api_switch_pending())

    def test_queued_group_checks_before_generation(self):
        self.spend.return_value = (0, 0, 280)
        server = acp.GeminiAcpServer()
        st = acp.SessionState('test', 'chat-sandbox', 'primary', 'low')
        with patch.object(api, 'generate_content') as generate, patch.object(server, 'send') as send:
            server._run_prompt_serial(1, st, [{'type':'text','text':'queued'}])
            generate.assert_not_called()
            self.assertEqual(send.call_args.args[0]['result']['stopReason'], 'cancelled')
            self.assertEqual(st.contents, [])
