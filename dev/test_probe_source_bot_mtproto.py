"""Synthetic MTProto probe tests. Never connects or logs in to Telegram."""
import io
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dev import probe_source_bot_mtproto as probe
from telethon import types
from telethon.sessions import MemorySession


class Message:
    id = 321
    from_id = types.PeerUser(12345)
    reply_to = SimpleNamespace(forum_topic=True, reply_to_top_id=7111, reply_to_msg_id=999)

    def __getattr__(self, name):
        raise AssertionError('Forbidden payload access')


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.was_disabled = probe.LOGGER.disabled
        probe.LOGGER.disabled = False
        self.output = io.StringIO()
        self.handler = logging.StreamHandler(self.output)
        probe.LOGGER.addHandler(self.handler)
        probe.LOGGER.setLevel(logging.INFO)

    def tearDown(self):
        probe.LOGGER.removeHandler(self.handler)
        probe.LOGGER.disabled = self.was_disabled

    def event(self, message=None, chat_id=probe.CHAT_ID, sender=None):
        return SimpleNamespace(chat_id=chat_id, message=message or Message(),
                               get_sender=AsyncMock(return_value=sender or types.User(id=12345, bot=True, username="demo_noticebot")))

    async def test_bot_sender_exact_six_fields_no_body_access(self):
        self.assertTrue(await probe.observe(self.event()))
        self.assertEqual(self.output.getvalue(),
                         'message_id=321 chat_id=-1009000000001 message_thread_id=7111 '
                         'from_user.id=12345 from_user.is_bot=True sender_chat_present=False\n')

    async def test_scope_rejected_before_sender_lookup(self):
        event = self.event(chat_id=-100111)
        self.assertFalse(await probe.observe(event))
        event.get_sender.assert_not_awaited()
        for header in (None, SimpleNamespace(forum_topic=False, reply_to_top_id=7111, reply_to_msg_id=7111),
                       SimpleNamespace(forum_topic=True, reply_to_top_id=412, reply_to_msg_id=7111)):
            message = Message()
            message.reply_to = header
            event = self.event(message)
            self.assertFalse(await probe.observe(event))
            event.get_sender.assert_not_awaited()
        self.assertEqual(self.output.getvalue(), '')

    async def test_root_topic_reply_fallback(self):
        message = Message()
        message.reply_to = SimpleNamespace(forum_topic=True, reply_to_top_id=None, reply_to_msg_id=7111)
        self.assertTrue(await probe.observe(self.event(message)))

    async def test_human_channel_and_missing_sender_not_misidentified_as_bot(self):
        self.assertFalse(await probe.observe(self.event(sender=types.User(id=12345, bot=False, username="other_user"))))
        for peer in (types.PeerChannel(987), types.PeerChat(987), None):
            message = Message()
            message.from_id = peer
            event = self.event(message)
            self.assertFalse(await probe.observe(event))
            event.get_sender.assert_not_awaited()
        self.assertEqual(self.output.getvalue(), '')

    async def test_sender_mismatch_never_reports_wrong_user_id(self):
        self.assertFalse(await probe.observe(self.event(sender=types.User(id=999, bot=True))))
        self.assertEqual(self.output.getvalue(), '')
        self.assertNotIn('999', self.output.getvalue())

    async def test_username_normalization_and_mismatch(self):
        for username in ('demo_noticebot', '@DEMO_NOTICEBOT', ' Demo_NoticeBot '):
            self.assertTrue(await probe.observe(self.event(sender=types.User(
                id=12345, bot=True, username=username))))
        self.assertEqual(len(self.output.getvalue().splitlines()), 3)
        self.assertNotIn('noticebot', self.output.getvalue().lower())
        self.output.seek(0)
        self.output.truncate()
        for username in (None, '', 'other_bot', 'demo_noticebot_other'):
            self.assertFalse(await probe.observe(self.event(sender=types.User(
                id=12345, bot=True, username=username))))
        self.assertEqual(self.output.getvalue(), '')

    async def test_login_hidden_prompts_and_2fa_without_display_name(self):
        client = SimpleNamespace(send_code_request=AsyncMock(), sign_in=AsyncMock(
            side_effect=[probe.SessionPasswordNeededError(None), types.User(id=1, bot=False)]))
        with patch.object(probe, 'getpass', side_effect=['synthetic-phone', 'synthetic-code', 'synthetic-password']):
            await probe.login(client)
        client.sign_in.assert_awaited_with(password='synthetic-password')
        self.assertEqual(self.output.getvalue(), '')

    async def test_bot_login_rejected(self):
        client = SimpleNamespace(send_code_request=AsyncMock(), sign_in=AsyncMock(return_value=types.User(id=1, bot=True)))
        with patch.object(probe, 'getpass', return_value='synthetic'):
            with self.assertRaises(ValueError):
                await probe.login(client)

    async def run_client(self, mode):
        client = MagicMock()
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client.log_out = AsyncMock()
        client.is_user_authorized = AsyncMock(return_value=True)
        client.is_connected.return_value = True
        async def dialogs():
            yield SimpleNamespace(id=probe.CHAT_ID, input_entity=types.InputPeerChannel(1, 2))
        client.iter_dialogs.side_effect = dialogs
        if mode == 'success':
            async def emit():
                await client.add_event_handler.call_args.args[0](self.event())
            async def wait(awaitable, timeout):
                await emit()
                await awaitable
        else:
            async def wait(awaitable, timeout):
                awaitable.close()
                raise TimeoutError()
        with patch.object(probe, 'TelegramClient', return_value=client) as constructor, patch.object(
                probe, 'login', new_callable=AsyncMock), patch.object(probe.asyncio, 'wait_for', side_effect=wait):
            if mode == 'success':
                await probe.run_probe(1, 'synthetic')
            else:
                with self.assertRaises(TimeoutError):
                    await probe.run_probe(1, 'synthetic')
        self.assertIsInstance(constructor.call_args.args[0], MemorySession)
        self.assertIs(constructor.call_args.kwargs['catch_up'], False)
        client.log_out.assert_awaited_once()
        client.disconnect.assert_awaited_once()
        client.send_message.assert_not_called()
        client.iter_messages.assert_not_called()

    async def test_one_shot_memory_only_and_logout(self):
        await self.run_client('success')

    async def test_timeout_also_logs_out_and_disconnects(self):
        await self.run_client('timeout')


if __name__ == '__main__':
    unittest.main(verbosity=2)
