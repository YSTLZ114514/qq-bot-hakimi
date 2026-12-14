"""Run from the qq-bot-hakimi root using python -X utf8 /path/to/test_qq_alerts.py."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load('onebot-ws-guard')
wrapper = load('agy-acp-wrapper')


def send(message):
    return {'action': 'send_group_msg', 'params': {'group_id': 123, 'message': message}, 'echo': 'test'}


class TestAlerts(unittest.IsolatedAsyncioTestCase):
    def test_warning_variants(self):
        for prefix in ['', '\u26a0 ', '\u26a0\ufe0f ', '\u26a0\ufe0e ']:
            text = prefix + 'Verification Required'
            with self.subTest(prefix=ascii(prefix), layer='wrapper'):
                self.assertTrue(wrapper.is_upstream_error_text(text))
            with self.subTest(prefix=ascii(prefix), layer='guard'):
                self.assertTrue(guard.is_blocked_outbound(send(text)))

    def test_quoted_notice(self):
        self.assertTrue(guard.is_blocked_outbound(send('[CQ:reply,id=101]⚠️ Authentication Required')))

    def test_real_chat_still_allowed(self):
        for text in ['你看见 Verification Required 了吗', '刚才显示 ⚠️ Verification Required', '今天下雨', '⚠️ 出门记得带伞']:
            self.assertFalse(guard.is_blocked_outbound(send(text)))
            self.assertFalse(wrapper.is_upstream_error_text(text))

    def test_warning_not_offered_for_repeat(self):
        b = guard.GuardBridge()
        with patch.object(guard, '_plugin_enabled', return_value=True), \
             patch.object(guard.repeat_chain, 'ENABLED', True), patch.object(guard.repeat_chain, 'MIN_COUNT', 2):
            for uid in ['1', '2']:
                info = dict(user_id=uid, priority=False, soft_call=False, ignore=False)
                result = b.track_repeat('g:123', {'message': '⚠ Verification Required'}, info)
                self.assertNotEqual(result, 'offer')

    async def follow(self, text):
        b = guard.GuardBridge()
        b.client_ws = Mock(closed=False, send_text=AsyncMock())
        b.upstream_ws = Mock(closed=False, send_text=AsyncMock())
        b.repeat_offers['g:123'] = {'offered_ts': time.time(), 'followed_ts': 0,
                                    'segs': [{'type': 'text', 'data': {'text': text}}]}
        with patch.object(guard, '_plugin_enabled', side_effect=lambda p: p == 'repeat_chain'), \
             patch.object(guard.bot_permissions, 'is_allowed', return_value=True), \
             patch.object(guard, '_apply_ws_outbound_hooks', side_effect=lambda o,r,c: (o,r,False)), \
             patch.object(guard, '_history_archive_enabled', return_value=False):
            await b.handle_client_message(json.dumps(send(guard.repeat_chain.FOLLOW_TOKEN)))
        return b

    async def test_repeat_does_not_rebroadcast_notices(self):
        b = await self.follow('⚠️ Verification Required')
        b.upstream_ws.send_text.assert_not_awaited()
        b.client_ws.send_text.assert_awaited_once()

    async def test_normal_repeat_preserved(self):
        b = await self.follow('周末快乐')
        b.upstream_ws.send_text.assert_awaited_once()

    def test_failed_delivery_retries_and_success_cools_down(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wrapper, 'ADMIN_QQ_IDS', {'12345'}), \
             patch.object(wrapper, '_API_ERR_ALERT_FILE', str(Path(tmp) / 'alerts.json')), \
             patch.object(wrapper.onebot_common, 'napcat_api_post', side_effect=[(False,None,'offline'),(True,{},'')]) as post:
            for _ in range(3):
                wrapper._notify_admin_api_error_once('Verification Required')
            self.assertEqual(post.call_count, 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
