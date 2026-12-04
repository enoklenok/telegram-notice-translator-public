"""Synthetic offline tests of shared skip decisions and DEV-only safe reporting."""
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import forward_test as dev
from dev import test_forward_test as forward_tests
from telegram import Message


class SkipTests(unittest.IsolatedAsyncioTestCase):
    setUp = forward_tests.ForwardTests.setUp
    tearDown = forward_tests.ForwardTests.tearDown
    update = forward_tests.ForwardTests.update

    async def test_content_reasons_no_db_api_or_reply(self):
        document = dict(file_id='synthetic', file_unique_id='synthetic')
        cases = [
            (dict(entities=[dict(type='code', offset=0, length=3, url='https://secret')]),
             'unsupported_entity entity_type=code'),
            (dict(entities=[dict(type='code', offset=0, length=3)]),
             'unsupported_entity entity_type=code'),
            (dict(text='English https://secret'), 'no_korean'),
            (dict(text=None), 'unsupported_message_type'),
            (dict(text=None, document=document), 'caption_missing'),
            (dict(text='공지', entities=[dict(type='custom_emoji', offset=0, length=1,
                                              custom_emoji_id='private-id'),
                                       dict(type='spoiler', offset=1, length=1)]),
             'custom_emoji_spoiler_combination'),
            (dict(entities=[dict(type='spoiler', offset=-1, length=1)]), 'invalid_entity'),
            (dict(text='😀 공지', entities=[dict(type='spoiler', offset=1, length=1)]), 'invalid_entity'),
        ]
        with patch.object(app, 'translate') as translate, patch.object(
                Message, 'reply_text', new_callable=AsyncMock) as reply:
            for changes, reason in cases:
                with self.subTest(reason=reason):
                    self.output.seek(0)
                    self.output.truncate()
                    await dev.handle_forward(self.update(**changes), self.context)
                    self.assertEqual(self.output.getvalue(),
                                     f'status=dev_skipped source_message_id=11 reason={reason}\n')
            translate.assert_not_called()
            reply.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertFalse(self.cfg['rate_limit'].recent)

    async def test_poll_reasons(self):
        base = dict(type='regular', question='공지', options=[SimpleNamespace(text='예', text_entities=()),
                    SimpleNamespace(text='아니오', text_entities=())], question_entities=())
        cases = [(dict(question_entities=('synthetic',)), 'poll_entity_present'),
                 (dict(options=[SimpleNamespace(text='예', text_entities=('synthetic',)),
                                SimpleNamespace(text='아니오', text_entities=())]), 'poll_entity_present'),
                 (dict(type='unknown'), 'unsupported_poll_type'),
                 (dict(options=[]), 'invalid_poll_options'),
                 (dict(question='English', options=[SimpleNamespace(text='a', text_entities=()),
                                                   SimpleNamespace(text='b', text_entities=())]), 'no_korean')]
        for changes, reason in cases:
            message = SimpleNamespace(poll=SimpleNamespace(**{**base, **changes}))
            self.assertEqual(app.message_skip_reason(message), app.SkipReason(reason))
        self.assertIsNone(app.message_skip_reason(SimpleNamespace(poll=SimpleNamespace(**base))))

    async def test_production_content_and_duplicate_report_metadata(self):
        self.cfg.update(chat_id=-100456, thread_id=8, bot_id=456)
        sender = {'from': dict(id=456, is_bot=True, first_name='PrivateName', username='source_test_bot')}
        with patch.object(app, 'translate') as translate, patch.object(
                Message, 'reply_text', new_callable=AsyncMock) as reply:
            await app.handle(self.update(text='English', **sender), self.context)
            self.store.claim(-100456, 11)
            await app.handle(self.update(**sender), self.context)
            translate.assert_not_called()
            reply.assert_not_called()
        self.assertIn('skip_reason=no_korean', self.output.getvalue())
        self.assertIn('skip_reason=duplicate', self.output.getvalue())
        self.assertNotIn('PrivateName', self.output.getvalue())

    async def test_dev_duplicate_and_claim_race(self):
        self.store.claim(-100456, 11)
        before = self.store.db.execute('SELECT * FROM messages').fetchall()
        with patch.object(app, 'translate') as translate:
            await dev.handle_forward(self.update(), self.context)
            self.assertEqual(self.output.getvalue(),
                             'status=dev_skipped source_message_id=11 reason=duplicate\n')
            self.assertEqual(before, self.store.db.execute('SELECT * FROM messages').fetchall())
            self.output.seek(0)
            self.output.truncate()
            with patch.object(self.store, 'claim', return_value=False):
                await dev.handle_forward(self.update(message_id=12), self.context)
            translate.assert_not_called()
        self.assertIn('source_message_id=12 reason=duplicate', self.output.getvalue())

    async def test_rate_limit_retains_existing_status(self):
        with patch.object(self.cfg['rate_limit'], 'allow', return_value=False):
            await dev.handle_forward(self.update(), self.context)
        self.assertEqual(self.output.getvalue(), 'status=rate_limited source_message_id=11\n')
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'rate_limited')

    def test_untrusted_reason_and_entity_never_logged(self):
        dev.log_skip(11, app.SkipReason('secret https://private\nforged'))
        dev.log_skip(12, app.SkipReason('unsupported_entity', 'secret https://private\nforged'))
        self.assertEqual(self.output.getvalue(),
                         'status=dev_skipped source_message_id=11 reason=unknown\n'
                         'status=dev_skipped source_message_id=12 reason=unsupported_entity entity_type=unknown\n')

    def test_first_reason_follows_existing_short_circuit_order(self):
        update = self.update(text='English', entities=[dict(type='bold', offset=0, length=3)])
        self.assertEqual(app.message_skip_reason(update.message), app.SkipReason('no_korean'))
        update = self.update(entities=[dict(type='bold', offset=-1, length=3)])
        self.assertEqual(app.message_skip_reason(update.message), app.SkipReason('invalid_entity'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
