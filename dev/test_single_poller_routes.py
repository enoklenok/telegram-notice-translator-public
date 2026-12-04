"""Offline single-poller route isolation tests; temporary ledgers and mocked APIs."""
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.was_disabled = app.LOGGER.disabled
        app.LOGGER.disabled = False
        regression.FlowTests.setUp(self)
        self.test_store = app.Store(Path(self.tmp.name) / 'forward_test.sqlite3')
        self.test_cfg = dict(forward_test_mode=True, test_chat_id=-100456, test_thread_id=8,
                             test_user_id=456, store=self.test_store, rate_limit=app.RateLimit(),
                             api_key='synthetic', labels={})
        self.cfg['forward_test'] = self.test_cfg

    def tearDown(self):
        self.test_store.close()
        regression.FlowTests.tearDown(self)
        app.LOGGER.disabled = self.was_disabled

    update = regression.FlowTests.update

    def forward(self, **changes):
        fields = dict(chat=dict(id=-100456, type='supergroup'), message_thread_id=8,
                      forward_origin=dict(type='hidden_user', date=0, sender_user_name='Synthetic'))
        fields['from'] = dict(id=456, is_bot=False, first_name='Synthetic')
        return self.update(**{**fields, **changes})

    async def run_route(self, update):
        with patch.object(app, 'translate', return_value='Synthetic translation') as translate:
            await app.route_update(update, self.context)
        return translate

    def count(self, store):
        return store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0]

    async def test_production_message_uses_only_production_state(self):
        await self.run_route(self.update())
        self.assertEqual(self.count(self.store), 1)
        self.assertEqual(self.count(self.test_store), 0)
        self.assertEqual(len(self.cfg['rate_limit'].recent), 1)
        self.assertEqual(len(self.test_cfg['rate_limit'].recent), 0)
        self.assertIn('sender_id_match=true', self.log.getvalue())

    async def test_wrong_production_bot_never_enters_test_route(self):
        translate = await self.run_route(self.update(**{'from': dict(id=999, is_bot=True, first_name='Synthetic')}))
        translate.assert_not_called()
        self.assertEqual(self.count(self.store), 0)
        self.assertEqual(self.count(self.test_store), 0)
        self.reply.assert_not_awaited()

    async def test_forward_reply_attaches_to_test_message_and_only_test_ledger(self):
        update = self.forward()
        await self.run_route(update)
        self.assertEqual(self.count(self.store), 0)
        self.assertTrue(self.test_store.contains(-100456, update.message.message_id))
        self.assertEqual(len(self.cfg['rate_limit'].recent), 0)
        self.assertEqual(len(self.test_cfg['rate_limit'].recent), 1)
        self.assertTrue(self.reply.call_args.kwargs['do_quote'])
        with patch.object(app, 'send_once_more', new_callable=AsyncMock,
                          return_value=SimpleNamespace(message_id=901)) as send:
            await self.run_route(self.forward(message_id=12))
            self.assertEqual(send.call_args.args[0].chat_id, -100456)
            self.assertEqual(send.call_args.args[0].message_thread_id, 8)
            self.assertEqual(send.call_args.args[0].message_id, 12)
        self.assertNotIn('stage=source_validation', self.log.getvalue())

    async def test_rejected_test_senders_and_direct_messages_are_silent(self):
        for fields in (dict(forward_origin=None), {'from': dict(id=999, is_bot=False, first_name='Synthetic')},
                       {'from': dict(id=456, is_bot=True, first_name='Synthetic')}, {'from': None},
                       dict(message_thread_id=99), dict(sender_chat=dict(id=-100456, type='supergroup')),
                       dict(chat=dict(id=-100456, type='private'))):
            translate = await self.run_route(self.forward(**fields))
            translate.assert_not_called()
        self.reply.assert_not_awaited()
        self.assertEqual(self.count(self.store), 0)
        self.assertEqual(self.count(self.test_store), 0)
        self.assertEqual(self.log.getvalue(), '')

    async def test_same_message_ids_have_independent_dedupe_and_rate_limits(self):
        await self.run_route(self.update())
        await self.run_route(self.forward())
        self.assertEqual(self.count(self.store), 1)
        self.assertEqual(self.count(self.test_store), 1)
        for update in (self.update(), self.forward()):
            translate = await self.run_route(update)
            translate.assert_not_called()
        with patch.object(self.test_cfg['rate_limit'], 'allow', return_value=False):
            translate = await self.run_route(self.forward(message_id=12))
            translate.assert_not_called()
            translate = await self.run_route(self.update(message_id=12))
            translate.assert_called_once()
        self.assertEqual(self.store.db.execute('SELECT status FROM messages WHERE source_message_id=12').fetchone()[0], 'sent')
        self.assertEqual(self.test_store.db.execute('SELECT status FROM messages WHERE source_message_id=12').fetchone()[0], 'rate_limited')
        self.assertNotIn('production_skip_diagnostics', self.test_cfg)

    async def test_disabled_dispatcher_cannot_process_forward(self):
        del self.cfg['forward_test']
        translate = await self.run_route(self.forward())
        translate.assert_not_called()
        self.assertEqual(self.count(self.store), 0)
        self.assertEqual(self.count(self.test_store), 0)

    async def test_shutdown_closes_both_ledgers(self):
        with patch.object(self.store, 'close') as production, patch.object(self.test_store, 'close') as test:
            await app.close_store(self.context.application)
            production.assert_called_once()
            test.assert_called_once()


class StartupTests(unittest.TestCase):
    def env(self):
        return dict(TELEGRAM_BOT_TOKEN='synthetic', GEMINI_API_KEY='synthetic',
                    TARGET_CHAT_ID='-1009000000001', TARGET_THREAD_ID='7111', TARGET_BOT_ID='9000000010',
                    ENABLE_FORWARD_TEST='1', TEST_CHAT_ID='-1009000000003', TEST_THREAD_ID='7131',
                    TEST_USER_ID='9000000030')

    def launch(self, env):
        builder = MagicMock()
        builder.token.return_value = builder
        builder.concurrent_updates.return_value = builder
        builder.post_shutdown.return_value = builder
        application = builder.build.return_value
        application.bot_data = {}
        with patch.dict(os.environ, env, clear=True), patch.object(app, 'configure_logging'), patch.object(
                app, 'Store') as production, patch.object(app, 'open_forward_store') as test, patch.object(
                app, 'preflight_labels', return_value={}), patch.object(app, 'preflight_data_directory'), patch.object(app.Application, 'builder', return_value=builder) as create:
            app.main()
        create.assert_called_once()
        application.run_polling.assert_called_once()
        self.assertEqual(application.add_handler.call_count, 1)
        return application, production, test

    def test_enabled_single_poller_separate_state_and_dispatcher(self):
        application, production, test = self.launch(self.env())
        self.assertEqual(application.add_handler.call_args.args[0].callback, app.route_update)
        self.assertIs(application.bot_data['store'], production.return_value)
        self.assertIs(application.bot_data['forward_test']['store'], test.return_value)
        self.assertIsNot(application.bot_data['rate_limit'], application.bot_data['forward_test']['rate_limit'])
        test.assert_called_once_with('data/forward_test.sqlite3', 'data/messages.sqlite3')
        self.assertEqual(application.bot_data['forward_test']['test_user_id'], 9000000030)

    def test_disabled_or_unset_is_original_production_handler_and_no_test_store(self):
        for enabled in ('0', None):
            env = self.env()
            if enabled is None:
                del env['ENABLE_FORWARD_TEST']
            else:
                env['ENABLE_FORWARD_TEST'] = enabled
            env['TEST_CHAT_ID'] = 'invalid-ignored-when-disabled'
            application, _, test = self.launch(env)
            self.assertEqual(application.add_handler.call_args.args[0].callback, app.handle)
            self.assertNotIn('forward_test', application.bot_data)
            test.assert_not_called()

    def test_invalid_enabled_config_and_overlap_fail_closed(self):
        for fields in (dict(ENABLE_FORWARD_TEST='true'), dict(TEST_CHAT_ID='-1009000000001'),
                       dict(TEST_CHAT_ID='1'), dict(TEST_THREAD_ID='0'), dict(TEST_USER_ID='0'),
                       dict(TEST_USER_ID='invalid')):
            with patch.dict(os.environ, {**self.env(), **fields}, clear=True):
                with self.assertRaises(ValueError):
                    app.load_forward_config(-1009000000001)
        env = self.env()
        del env['TEST_USER_ID']
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(KeyError):
                app.load_forward_config(-1009000000001)


if __name__ == '__main__':
    unittest.main(verbosity=2)
