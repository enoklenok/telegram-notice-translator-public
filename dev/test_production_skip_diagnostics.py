"""Production diagnostics tests with synthetic inputs, mocked APIs and temporary DBs."""
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression
from dev import forward_test
from types import SimpleNamespace


class ProductionDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.was_disabled = app.LOGGER.disabled
        app.LOGGER.disabled = False
        regression.FlowTests.setUp(self)

    def tearDown(self):
        regression.FlowTests.tearDown(self)
        app.LOGGER.disabled = self.was_disabled
    update = regression.FlowTests.update
    run_flow = regression.FlowTests.run_flow

    def diagnostic_rows(self):
        return [dict(field.split('=', 1) for field in line.split())
                for line in self.log.getvalue().splitlines() if ' stage=' in line]

    def identity_rows(self):
        return [dict(field.split('=', 1) for field in line.split())
                for line in self.log.getvalue().splitlines() if line.startswith('source_message_id=')]

    async def test_scoped_identity_is_exact_four_fields_and_does_not_authorize_sender(self):
        update = self.update(**{'from': dict(id=987654, is_bot=True,
            first_name='PRIVATE_NAME', username='PRIVATE_USERNAME')},
            text='비밀 https://PRIVATE_URL 010-0000-0000')
        mocked = await self.run_flow(update)
        mocked.assert_not_called()
        self.reply.assert_not_awaited()
        self.assertEqual(self.identity_rows(), [{'source_message_id':'11', 'from_user.id':'987654',
            'from_user.is_bot':'true', 'sender_chat_present':'false'}])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        for value in ('PRIVATE_NAME', 'PRIVATE_USERNAME', 'PRIVATE_URL', '010-0000-0000', '비밀'):
            self.assertNotIn(value, self.log.getvalue())

    async def test_unmatched_scope_and_missing_user_have_no_identity_log(self):
        for fields in (dict(chat=dict(id=-100999, type='supergroup')),
                       dict(message_thread_id=999), dict(message_thread_id=None), {'from':None}):
            mocked = await self.run_flow(self.update(**fields))
            mocked.assert_not_called()
        self.assertEqual(self.identity_rows(), [])

    async def test_scoped_human_and_sender_chat_metadata_still_rejected(self):
        update = self.update(**{'from': dict(id=456, is_bot=False, first_name='PRIVATE_NAME')},
            sender_chat=dict(id=-100123, type='supergroup'))
        mocked = await self.run_flow(update)
        mocked.assert_not_called()
        self.assertEqual(self.identity_rows()[0]['from_user.is_bot'], 'false')
        self.assertEqual(self.identity_rows()[0]['sender_chat_present'], 'true')
        self.reply.assert_not_awaited()

    def test_identity_helper_never_accesses_payload_or_username(self):
        class User:
            id = 123
            is_bot = True
            def __getattr__(self, name):
                raise AssertionError('Forbidden user field')
        class Message:
            chat_id = -100123
            message_thread_id = 7
            message_id = 11
            from_user = User()
            sender_chat = None
            def __getattr__(self, name):
                raise AssertionError('Forbidden payload field')
        app.log_scoped_source_identity(Message(), self.cfg)
        self.assertEqual(len(self.identity_rows()), 1)

    async def test_each_source_gate_reports_reason_without_processing(self):
        sender = dict(id=123, is_bot=True, first_name='PRIVATE_NAME', username='source_test_bot')
        cases = [({'chat': dict(id=-100999, type='supergroup')}, 'chat_mismatch'),
                 ({'message_thread_id': 999}, 'thread_mismatch'),
                 ({'from': None}, 'from_user_missing'),
                 ({'from': {**sender, 'is_bot': False}}, 'sender_not_bot'),
                 ({'sender_chat': dict(id=-100123, type='supergroup')}, 'sender_chat_present'),
                 ({'from': {**sender, 'id': 999}}, 'sender_id_mismatch'),
                 ({'from': {**sender, 'id': 998, 'username': 'private_username'}}, 'sender_id_mismatch'),
                 ({'chat': dict(id=123, type='private')}, 'chat_type_mismatch')]
        for fields, reason in cases:
            self.log.seek(0); self.log.truncate()
            mocked = await self.run_flow(self.update(**fields))
            mocked.assert_not_called()
            self.assertEqual(self.diagnostic_rows()[0]['skip_reason'], reason)
            self.assertEqual(self.diagnostic_rows()[0]['stage'], 'source_validation')
        self.reply.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertNotIn('private_username', self.log.getvalue())
        self.assertNotIn('PRIVATE_NAME', self.log.getvalue())

    async def test_content_reasons_and_metadata_field_allowlist(self):
        for fields, reason in [(dict(text=None, document=dict(file_id='test', file_unique_id='test')),
                                'no_translatable_content'),
                               (dict(entities=[dict(type='code', offset=0, length=2,
                                                    url='https://PRIVATE_URL')]), 'unsupported_entity')]:
            self.log.seek(0); self.log.truncate()
            mocked = await self.run_flow(self.update(**fields))
            mocked.assert_not_called()
            row = self.diagnostic_rows()[0]
            self.assertEqual(row['skip_reason'], reason)
            allowed = {'status','source_message_id','stage','skip_reason','entity_type','chat_match',
                       'thread_match','sender_is_bot','sender_chat_present','sender_id_match',
                       'has_text','has_caption','media_type'}
            self.assertLessEqual(set(row), allowed)
            self.assertNotIn('PRIVATE_URL', self.log.getvalue())
        self.reply.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)

    async def test_placeholder_failure_keeps_failed_state_without_reply(self):
        await self.run_flow(self.update(text='비밀 https://PRIVATE_URL'), 'Translation without placeholder')
        row = self.diagnostic_rows()[-1]
        self.assertEqual(row['skip_reason'], 'placeholder_validation_failure')
        self.assertEqual(row['stage'], 'restore_urls')
        self.reply.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'failed')
        for private in ('비밀', 'PRIVATE_URL', 'Translation without placeholder'):
            self.assertNotIn(private, self.log.getvalue())

    async def test_gemini_failure_retains_retry_and_hides_exception(self):
        with patch.object(app, 'translate', side_effect=app.ApiFailure(503)) as translate, patch.object(
                app.asyncio, 'sleep', new_callable=AsyncMock):
            await app.handle(self.update(), self.context)
        self.assertEqual(translate.call_count, 2)
        self.assertEqual(self.diagnostic_rows()[-1]['skip_reason'], 'gemini_api_failure')
        self.reply.assert_not_awaited()

    async def test_success_and_duplicate_leave_delivery_semantics_unchanged(self):
        await self.run_flow(self.update())
        self.assertEqual(self.diagnostic_rows()[-1]['status'], 'sent')
        mocked = await self.run_flow(self.update())
        mocked.assert_not_called()
        self.assertEqual(self.diagnostic_rows()[-1]['skip_reason'], 'duplicate')
        self.assertEqual(self.reply.await_count, 1)
        self.assertNotIn('source_test_bot', self.log.getvalue())

    async def test_send_failure_reason_does_not_change_uncertain_delivery(self):
        from telegram.error import TimedOut
        self.reply.side_effect = TimedOut('PRIVATE_TOKEN https://PRIVATE_URL 010-0000-0000')
        await self.run_flow(self.update())
        row = self.diagnostic_rows()[-1]
        self.assertEqual(row['stage'], 'telegram_send')
        self.assertEqual(row['skip_reason'], 'telegram_send_failure')
        self.assertEqual(self.reply.await_count, 1)
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'uncertain')
        for private in ('PRIVATE_TOKEN', 'PRIVATE_URL', '010-0000-0000'):
            self.assertNotIn(private, self.log.getvalue())

    def test_unknown_reason_stage_and_entity_cannot_inject_content(self):
        app.log_production_diagnostic(self.update().message, self.cfg, 'private-status',
                                      'private-stage', 'private-reason', 'https://PRIVATE_ENTITY')
        row = self.diagnostic_rows()[0]
        for key in ('status', 'stage', 'skip_reason', 'entity_type'):
            self.assertEqual(row[key], 'unknown')
        self.assertNotIn('private', self.log.getvalue().lower())

    async def test_forward_dev_still_uses_dev_only_skip_logs(self):
        self.cfg.update(forward_test_mode=True, test_chat_id=-100123, test_thread_id=7, test_user_id=456)
        update = self.update(text='English', **{'from': dict(id=456, is_bot=False, first_name='PRIVATE'),
            'forward_origin': dict(type='hidden_user', date=0, sender_user_name='PRIVATE')})
        await forward_test.handle_forward(update, self.context)
        self.assertIn('status=dev_skipped', self.log.getvalue())
        self.assertEqual(self.diagnostic_rows(), [])
        self.assertNotIn('production_skip_diagnostics', self.cfg)


if __name__ == '__main__':
    unittest.main(verbosity=2)
