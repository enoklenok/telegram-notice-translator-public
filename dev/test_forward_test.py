"""Offline DEV authorization and shared-pipeline tests; synthetic inputs only."""
import io
import logging
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import forward_test as dev
from telegram import Message, Update


class ForwardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = app.Store(Path(self.tmp.name) / 'test.sqlite3')
        self.cfg = dict(forward_test_mode=True, test_chat_id=-100456, test_thread_id=8,
                        test_user_id=456, api_key='synthetic-key', labels={},
                        store=self.store, rate_limit=app.RateLimit())
        self.context = SimpleNamespace(application=SimpleNamespace(bot_data=self.cfg))
        self.output = io.StringIO()
        self.handler = logging.StreamHandler(self.output)
        app.LOGGER.addHandler(self.handler)
        app.LOGGER.setLevel(logging.INFO)

    def tearDown(self):
        app.LOGGER.removeHandler(self.handler)
        self.store.close()
        self.tmp.cleanup()

    def update(self, **changes):
        message = dict(message_id=11, date=0, chat=dict(id=-100456, type='supergroup'),
                       message_thread_id=8, text='테스트 https://example.org/private',
                       forward_origin=dict(type='hidden_user', date=0, sender_user_name='Synthetic'))
        message['from'] = dict(id=456, is_bot=False, first_name='Synthetic')
        message.update(changes)
        return Update.de_json(dict(update_id=1, message=message), None)

    async def test_every_rejected_condition_has_no_side_effect(self):
        cases = [dict(forward_test_mode=False), dict(forward_test_mode='1')]
        with patch.object(app, 'translate') as translate, patch.object(Message, 'reply_text', new_callable=AsyncMock) as reply:
            for change in cases:
                original = self.cfg.copy()
                self.cfg.update(change)
                await dev.handle_forward(self.update(), self.context)
                self.cfg.update(original)
            changes = [dict(chat=dict(id=-100457, type='supergroup')),
                       dict(chat=dict(id=-100456, type='private')), dict(message_thread_id=9),
                       dict(message_thread_id=None), {'from': None},
                       {'from': dict(id=457, is_bot=False, first_name='Other')},
                       {'from': dict(id=456, is_bot=True, first_name='Bot')},
                       dict(sender_chat=dict(id=-100456, type='supergroup')),
                       dict(forward_origin=None)]
            for change in changes:
                await dev.handle_forward(self.update(**change), self.context)
            await dev.handle_forward(Update(2), self.context)
            translate.assert_not_called()
            reply.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertEqual(self.output.getvalue(), '')
        self.assertEqual(len(self.cfg['rate_limit'].recent), 0)

    async def test_forward_shared_pipeline_dedupe_and_metadata_only(self):
        with patch.object(app, 'translate', return_value='Test __URL_0__') as translate, patch.object(
                Message, 'reply_text', new_callable=AsyncMock,
                return_value=SimpleNamespace(message_id=90)) as reply:
            await dev.handle_forward(self.update(), self.context)
            await dev.handle_forward(self.update(), self.context)
            self.assertEqual(translate.call_count, 1)
            self.assertEqual(reply.call_count, 1)
            self.assertEqual(reply.call_args.args[0], 'Test https://example.org/private')
            self.assertTrue(reply.call_args.kwargs['do_quote'])
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'sent')
        for private in ('테스트', 'Test ', 'https://', 'synthetic-key'):
            self.assertNotIn(private, self.output.getvalue())

    async def test_group_forward_authenticates_forwarder_not_origin(self):
        origin = dict(type='user', date=0,
                      sender_user=dict(id=999, is_bot=True, first_name='Source'))
        with patch.object(app, 'process_message', new_callable=AsyncMock, return_value=None) as process:
            await dev.handle_forward(self.update(chat=dict(id=-100456, type='group'),
                                                 forward_origin=origin), self.context)
            process.assert_awaited_once()
            process.reset_mock()
            origin['sender_user']['id'] = 456
            await dev.handle_forward(self.update(forward_origin=origin, **{
                'from': dict(id=999, is_bot=False, first_name='Other')}), self.context)
            process.assert_not_awaited()

    async def test_production_still_rejects_human_forward(self):
        self.cfg.update(chat_id=-100456, thread_id=8, bot_id=456)
        with patch.object(app, 'process_message', new_callable=AsyncMock, return_value=None) as process:
            await app.handle(self.update(), self.context)
            process.assert_not_called()

    async def test_unsupported_forward_uses_shared_skip(self):
        with patch.object(app, 'translate') as translate:
            await dev.handle_forward(self.update(text='English only'), self.context)
            translate.assert_not_called()
        self.assertFalse(self.store.contains(-100456, 11))

    async def test_shared_failure_does_not_log_exception_content(self):
        with patch.object(app, 'translate', side_effect=RuntimeError('sensitive translation https://private')):
            await dev.handle_forward(self.update(), self.context)
        self.assertNotIn('sensitive', self.output.getvalue())
        self.assertNotIn('https://', self.output.getvalue())
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'failed')


class ConfigTests(unittest.TestCase):
    def env(self):
        return dict(FORWARD_TEST_MODE='1', TEST_CHAT_ID='-100456', TEST_THREAD_ID='8',
                    TEST_USER_ID='456', TELEGRAM_BOT_TOKEN='synthetic', GEMINI_API_KEY='synthetic')

    def test_exact_flag_and_required_config(self):
        for value in ('', '0', 'true', 'yes'):
            with patch.dict(os.environ, {**self.env(), 'FORWARD_TEST_MODE': value}, clear=True):
                with self.assertRaises(ValueError):
                    dev.load_config()
        for key in self.env():
            env = self.env()
            del env[key]
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises((ValueError, KeyError)):
                    dev.load_config()
        with patch.dict(os.environ, self.env(), clear=True):
            _, cfg = dev.load_config()
            self.assertIs(cfg['forward_test_mode'], True)

    def test_invalid_ids_and_production_chat_rejected(self):
        for key, value in [('TEST_CHAT_ID', '1'), ('TEST_THREAD_ID', '0'),
                           ('TEST_USER_ID', '0'), ('TEST_CHAT_ID', 'invalid'),
                           ('TARGET_CHAT_ID', '-100456')]:
            with patch.dict(os.environ, {**self.env(), key: value}, clear=True):
                with self.assertRaises(ValueError):
                    dev.load_config()

    def test_ledger_separation_and_links_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            production = Path(folder) / 'messages.sqlite3'
            test = Path(folder) / 'forward_test.sqlite3'
            with patch.object(dev, 'PRODUCTION_DB', production), patch.object(dev, 'TEST_DB', test):
                prod_store = app.Store(production)
                prod_store.claim(-100123, 1)
                test_store = dev.open_test_store()
                self.assertFalse(test_store.contains(-100123, 1))
                test_store.close()
                prod_store.close()
                test.unlink()
                test.symlink_to(production)
                with self.assertRaises(ValueError):
                    dev.open_test_store()
                test.unlink()
                os.link(production, test)
                with self.assertRaises(ValueError):
                    dev.open_test_store()

    def test_disabled_startup_never_opens_store_or_network(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(dev, 'open_test_store') as store, patch.object(
                dev.Application, 'builder') as builder:
            with self.assertRaises(SystemExit):
                dev.main()
            store.assert_not_called()
            builder.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
