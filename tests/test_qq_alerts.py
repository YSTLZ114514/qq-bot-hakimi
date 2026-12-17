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

    async def test_location_rejection_before_split(self):
        text = '⚠ FAILED_PRECONDITION (code 400): User location is not supported for the API use.'
        await self.check_blocked_bubbles(text, 'location is not supported for the API use.')

    def test_status_envelopes_and_quoted_messages(self):
        for text in [
            '⚠️ FAILED_PRECONDITION (code 400): User',
            'location is not supported for the API use.',
            '[回复消息#-345] ⚠ FAILED_PRECONDITION (code 400): User location is not supported for the API use.',
            'NEW_PROVIDER_STATUS (code 503): 暂时不可用',
            '⚠ failed to construct executor: unknown model key',
            '⚠️ INVALID_ARGUMENT (code 400): request failed',
            '{"short_error":"error","error_code":400}',
        ]:
            with self.subTest(text=text):
                self.assertTrue(wrapper.is_upstream_error_text(text))
                self.assertTrue(guard.is_blocked_outbound(send('[CQ:reply,id=1][CQ:at,qq=2] ' + text)))
                self.assertTrue(guard.is_blocked_outbound(send([
                    {'type': 'reply', 'data': {'id': '1'}},
                    {'type': 'text', 'data': {'text': text}},
                ])))
        for text in ['我遇到 FAILED_PRECONDITION (code 400)', '⚠ 今天下雨', 'User location is important.']:
            self.assertFalse(guard.is_blocked_outbound(send(text)))

    async def test_network_notice_before_split(self):
        text = '⚠ There was a network issue connecting to the server, please try again.'
        await self.check_blocked_bubbles(text, 'please try again.')

    async def check_blocked_bubbles(self, text, tail):
        obj = send(text)
        first, rest = guard.split_outbound_for_bubbles(obj, min_chars=25, max_parts=2)
        self.assertEqual(rest, [tail])
        b = guard.GuardBridge()
        b.client_ws = Mock(closed=False, send_text=AsyncMock())
        b.upstream_ws = Mock(closed=False, send_text=AsyncMock())
        with patch.object(guard, '_history_archive_enabled', return_value=False), \
             patch.object(guard, '_plugin_enabled', return_value=False), \
             patch.object(guard, '_apply_ws_outbound_hooks', side_effect=lambda o,r,c: (o,r,False)), \
             patch.object(guard, 'split_outbound_for_bubbles', return_value=(obj, [])) as split:
            await b.handle_client_message(json.dumps(obj))
        b.upstream_ws.send_text.assert_not_awaited()
        split.assert_not_called()
        b.client_ws.send_text.assert_awaited_once()
        self.assertEqual(json.loads(b.client_ws.send_text.await_args.args[0])['echo'], 'test')
        self.assertFalse(b.pending_send_echoes)
        for part in (first, send(rest[0])):
            await b.handle_client_message(json.dumps(part))
        b.upstream_ws.send_text.assert_not_awaited()
        self.assertEqual(b.client_ws.send_text.await_count, 3)

    async def test_network_retry_fragment_not_sent_over_http(self):
        b = guard.GuardBridge()
        b.active_send_counts['g:123'] = 1
        with patch.object(guard.asyncio, 'sleep', new_callable=AsyncMock), \
             patch.object(guard, '_napcat_http_post', return_value=(True, {}, '')) as post:
            await b._send_split_followups('g:123', '123', '', False, [
                'please try again.', 'location is not supported for the API use.', '下次见',
            ])
        post.assert_called_once_with('/send_group_msg', {'group_id': 123, 'message': '下次见'}, 6.0)
        self.assertEqual(b.active_send_counts['g:123'], 0)

    def test_network_error_variants_and_normal_chat(self):
        base = 'There was a network issue connecting to the server'
        for text in [base, '⚠ ' + base + ', please try again.', '⚠️ ' + base + '.\nPlease try again.',
                     base.upper() + ', PLEASE TRY AGAIN LATER.', 'please try again.', 'Please try again later.']:
            with self.subTest(text=text):
                self.assertTrue(wrapper.is_upstream_error_text(text))
                self.assertTrue(guard.is_blocked_outbound(send('[CQ:reply,id=9]' + text)))
                self.assertTrue(guard.is_blocked_outbound(send([
                    {'type': 'reply', 'data': {'id': '9'}},
                    {'type': 'text', 'data': {'text': text[:15]}},
                    {'type': 'text', 'data': {'text': text[15:]}},
                ])))
        for text in ['please try again tomorrow.', '刚才看到 ' + base, base + ' yesterday, but I fixed it.',
                     '⚠️ 服务器明天维护', 'I had a network issue.']:
            self.assertFalse(guard.is_blocked_outbound(send(text)))
            self.assertFalse(wrapper.is_upstream_error_text(text))

    def test_network_alert_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wrapper, 'ADMIN_QQ_IDS', {'12345'}), \
             patch.object(wrapper, '_API_ERR_ALERT_FILE', str(Path(tmp) / 'alerts.json')), \
             patch.object(wrapper.onebot_common, 'napcat_api_post', return_value=(True, {}, '')) as post:
            wrapper._notify_admin_api_error_once('⚠ There was a network issue connecting to the server')
            wrapper._notify_admin_api_error_once('please try again.')
            wrapper._notify_admin_api_error_once('agent executor error: request failed: Post "https://example.org": EOF')
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.args[2], '/send_private_msg')
            self.assertIn('网络连接', post.call_args.args[3]['message'])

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
