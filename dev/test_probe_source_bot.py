"""Offline probe tests. No real credentials, Telegram calls or payload files."""
import io
import logging
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dev import probe_source_bot as probe


class MetadataMessage:
    chat_id = probe.CHAT_ID
    message_thread_id = probe.THREAD_ID
    message_id = 123
    from_user = SimpleNamespace(id=456, is_bot=True, username="demo_noticebot")
    sender_chat = None

    def __getattr__(self, name):
        raise AssertionError('Forbidden payload access')


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.was_disabled = probe.LOGGER.disabled
        probe.LOGGER.disabled = False
        self.output = io.StringIO()
        self.handler = logging.StreamHandler(self.output)
        self.old_level = probe.LOGGER.level
        probe.LOGGER.addHandler(self.handler)
        probe.LOGGER.setLevel(logging.INFO)

    def tearDown(self):
        probe.LOGGER.removeHandler(self.handler)
        probe.LOGGER.disabled = self.was_disabled
        probe.LOGGER.setLevel(self.old_level)

    async def test_exact_scope_outputs_only_six_fields_without_payload_access(self):
        await probe.observe(SimpleNamespace(message=MetadataMessage()), None)
        self.assertEqual(self.output.getvalue(),
                         'message_id=123 chat_id=-1009000000001 message_thread_id=7111 '
                         'from_user.id=456 from_user.is_bot=True sender_chat_present=False\n')

    async def test_other_scope_and_non_message_are_silent(self):
        for field, value in (('chat_id', -100123), ('message_thread_id', 1),
                             ('message_thread_id', None)):
            message = MetadataMessage()
            setattr(message, field, value)
            await probe.observe(SimpleNamespace(message=message), None)
        await probe.observe(SimpleNamespace(message=None), None)
        self.assertEqual(self.output.getvalue(), '')

    async def test_missing_user_and_other_usernames_are_silent(self):
        for user in (None, SimpleNamespace(id=789, is_bot=False, username=None),
                     SimpleNamespace(id=789, is_bot=True, username='other_bot')):
            message = MetadataMessage()
            message.from_user = user
            await probe.observe(SimpleNamespace(message=message), None)
        self.assertEqual(self.output.getvalue(), '')

    async def test_username_normalization(self):
        for username in ('demo_noticebot', '@DEMO_NOTICEBOT', ' Demo_NoticeBot '):
            message = MetadataMessage()
            message.from_user = SimpleNamespace(id=456, is_bot=True, username=username)
            await probe.observe(SimpleNamespace(message=message), None)
        self.assertEqual(len(self.output.getvalue().splitlines()), 3)
        self.assertNotIn('noticebot', self.output.getvalue().lower())

    async def test_errors_never_print_payload_or_token(self):
        await probe.on_error(object(), SimpleNamespace(error=RuntimeError('private token https://secret')))
        self.assertEqual(self.output.getvalue(), '')


class StartupTests(unittest.TestCase):
    def test_only_token_required_and_polling_mocked(self):
        builder = MagicMock()
        builder.token.return_value = builder
        builder.concurrent_updates.return_value = builder
        with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 'synthetic-token'}, clear=True), patch.object(
                probe, 'configure_logging'), patch.object(probe.Application, 'builder', return_value=builder):
            probe.main()
        builder.token.assert_called_once_with('synthetic-token')
        application = builder.build.return_value
        application.run_polling.assert_called_once_with(allowed_updates=['message'], drop_pending_updates=False)
        self.assertEqual(application.add_handler.call_count, 1)
        application.add_error_handler.assert_called_once_with(probe.on_error)

    def test_missing_token_stops_before_polling(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(probe, 'configure_logging'), patch.object(
                probe.Application, 'builder') as builder:
            with self.assertRaises(SystemExit):
                probe.main()
            builder.assert_not_called()

    def test_dependency_logging_is_suppressed(self):
        from telegram.ext import Application
        probe.configure_logging()
        self.assertTrue(logging.getLogger('httpx').disabled)
        self.assertFalse(probe.LOGGER.propagate)
        self.assertTrue(any(isinstance(h, logging.NullHandler) for h in logging.getLogger().handlers))


if __name__ == '__main__':
    unittest.main(verbosity=2)
