"""Exercise the real inbound path with mock sockets and no QQ or Gemini requests."""
import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
from test_guard_ambient import guard


def event(mid, text, uid=81, group=False, mention=False):
    segments = [{'type': 'text', 'data': {'text': text}}]
    if mention:
        segments.insert(0, {'type': 'at', 'data': {'qq': '90'}})
    return json.dumps(dict(post_type='message', message_type='group' if group else 'private',
                           user_id=uid, group_id=100 if group else None, message_id=mid,
                           sender={'nickname': 'sender'}, message=segments, raw_message=text))


class TestBurst(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.b = guard.GuardBridge()
        self.b.client_ws = Mock(closed=False, send_text=AsyncMock())
        self.send = self.b.client_ws.send_text
        self.enterContext(patch.multiple(guard, BURST_WAIT=0.05, GROUP_PACE_MIN_SECS=0.01,
            GROUP_PACE_MAX_SECS=0.01, BOT_QQ_ID='90', ADMIN_QQ_IDS={'82'},
            GROUP_WHITELIST_ENABLED=False, _maybe_reload_live_guard_flags=lambda: None,
            _history_archive_enabled=lambda: False, _plugin_enabled=lambda p: False,
            _apply_ws_inbound_hooks=lambda obj, raw, ctx: (obj, raw, False)))

    async def test_dm_waits_for_last_bubble(self):
        await self.b.handle_upstream_message(event(1, '刚起床'))
        await asyncio.sleep(0.01)
        await self.b.handle_upstream_message(event(2, '昨晚又熬夜了'))
        self.send.assert_not_awaited()
        await self.b.dm_pace_tasks['dm:81']
        self.send.assert_awaited_once()
        obj = json.loads(self.send.await_args.args[0])
        self.assertEqual(guard.extract_outbound_text(obj), '刚起床\n昨晚又熬夜了')
        self.assertEqual(obj['message_id'], 2)
        self.assertIn('dm:81', self.b.burst_chats)

    async def test_group_direct_plus_followup(self):
        await self.b.handle_upstream_message(event(1, '刚起床', group=True, mention=True))
        await self.b.handle_upstream_message(event(2, '昨晚又熬夜了', group=True))
        self.assertFalse(self.b._append_group_burst('g:100', event(3, 'other', 82, True), 'admin', {'user_id':'82'}))
        await self.b.group_pace_tasks['g:100']
        self.send.assert_awaited_once()
        obj = json.loads(self.send.await_args.args[0])
        self.assertEqual(guard.extract_outbound_text(obj), '刚起床\n昨晚又熬夜了')
        self.assertEqual(obj['message'][0]['type'], 'at')
        self.assertEqual(self.b.active_turn_role['g:100'], 'member')
        self.assertIn('g:100', self.b.burst_chats)

    async def test_independent_senders_and_commands(self):
        await self.b.handle_upstream_message(event(1, 'hello'))
        await self.b.handle_upstream_message(event(2, '/help', 82))
        self.send.assert_awaited_once()
        await self.b.handle_upstream_message(event(3, 'another person', 82))
        await asyncio.gather(*self.b.dm_pace_tasks.values())
        self.assertEqual(self.send.await_count, 3)

    async def test_dm_retry_preserves_unsent_only(self):
        self.b.priority_queues['dm:81'].append((event(1, 'first'), 'member'))
        self.send.side_effect = OSError('offline')
        with patch.object(self.b, '_retry_dm'):
            await self.b.drain_next('dm:81')
        self.assertEqual(len(self.b.priority_queues['dm:81']), 1)
        self.assertNotIn('dm:81', self.b.active_turn_role)
        self.send.side_effect = None
        await self.b._resume_pending()
        await self.b._resume_pending()
        self.assertFalse(self.b.priority_queues['dm:81'])
        self.assertEqual(self.send.await_count, 2)

    async def test_reconnect_rearms_paced_group(self):
        await self.b.handle_upstream_message(event(1, 'hello', group=True, mention=True))
        self.b.client_ws.closed = True
        await self.b.group_pace_tasks['g:100']
        self.b.client_ws.closed = False
        await self.b._resume_pending()
        await self.b.group_pace_tasks['g:100']
        self.send.assert_awaited_once()

    async def test_stale_priority_expires(self):
        self.b.priority_queues['dm:81'].append((event(1, 'old'), 'member'))
        self.b.disconnected_at = time.monotonic() - guard.DM_BUSY_TTL_SECS - 1
        await self.b._resume_pending()
        self.send.assert_not_awaited()
