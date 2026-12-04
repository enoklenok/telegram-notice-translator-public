"""Unsupported Message shape diagnostics; synthetic inputs only, no live APIs."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression


class MessageFieldDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.was_disabled = app.LOGGER.disabled
        app.LOGGER.disabled = False
        regression.FlowTests.setUp(self)

    def tearDown(self):
        regression.FlowTests.tearDown(self)
        app.LOGGER.disabled = self.was_disabled

    update = regression.FlowTests.update
    run_flow = regression.FlowTests.run_flow

    def rows(self):
        return [dict(item.split('=', 1) for item in line.split())
                for line in self.log.getvalue().splitlines() if 'message_field=' in line]

    async def test_checklist_reports_only_shape_and_keeps_skip_side_effect_free(self):
        update = self.update(text=None, checklist=dict(title='PRIVATE_TITLE', tasks=[
            dict(id=1, text='PRIVATE_TASK https://PRIVATE_URL'), dict(id=2, text='PRIVATE_TASK')]))
        mocked = await self.run_flow(update)
        mocked.assert_not_called()
        self.reply.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertIn('skip_reason=unsupported_message_type', self.log.getvalue())
        checklist = next(row for row in self.rows() if row['message_field'] == 'checklist')
        self.assertEqual(checklist, dict(source_message_id='11', message_field='checklist',
                                         present='true', task_count='2'))
        for secret in ('PRIVATE_TITLE', 'PRIVATE_TASK', 'PRIVATE_URL', 'source_test_bot'):
            self.assertNotIn(secret, self.log.getvalue())

    async def test_requested_absent_fields_are_explicit(self):
        await self.run_flow(self.update(text=None))
        rows = {row['message_field']: row for row in self.rows()}
        for name in ('checklist', 'poll', 'photo', 'document', 'video', 'animation',
                     'story', 'video_note', 'paid_media', 'forum_topic_created'):
            self.assertEqual(rows[name]['present'], 'false')
        self.assertEqual(rows['checklist']['task_count'], '0')
        self.assertEqual(rows['photo']['count'], '0')

    async def test_service_messages_and_unknown_fields_without_values(self):
        for fields, name in ((dict(forum_topic_created=dict(name='PRIVATE_TOPIC', icon_color=123)),
                              'forum_topic_created'),
                             (dict(new_chat_title='PRIVATE_TITLE'), 'new_chat_title'),
                             (dict(future_attachment={'text': 'PRIVATE_VALUE', 'token': 'PRIVATE_TOKEN'}),
                              'future_attachment')):
            self.log.seek(0); self.log.truncate()
            mocked = await self.run_flow(self.update(text=None, **fields))
            mocked.assert_not_called()
            self.assertEqual(next(row for row in self.rows() if row['message_field'] == name)['present'], 'true')
            self.assertNotIn('PRIVATE_', self.log.getvalue())
        self.reply.assert_not_awaited()

    def test_attachment_presence_counts_never_serialize_nested_values(self):
        fields = dict(checklist=SimpleNamespace(tasks=[object(), object()]), poll=object(),
                      photo=[object()], document=object(), video=object(), animation=object(),
                      story=object(), video_note=object(), paid_media=object())
        app.log_message_field_diagnostic(SimpleNamespace(message_id=7801, **fields))
        rows = {row['message_field']: row for row in self.rows()}
        for name in fields:
            self.assertEqual(rows[name]['present'], 'true')
        for row in rows.values():
            self.assertLessEqual(set(row), {'source_message_id', 'message_field', 'present', 'count', 'task_count'})
        self.assertEqual(rows['photo']['count'], '1')
        self.assertNotIn('object at', self.log.getvalue())

    async def test_rejected_source_never_triggers_shape_diagnostic(self):
        await self.run_flow(self.update(text=None, message_thread_id=999,
                                       future_attachment={'secret': 'PRIVATE_VALUE'}))
        self.assertEqual(self.rows(), [])
        self.assertNotIn('future_attachment', self.log.getvalue())

    async def test_success_and_captionless_media_keep_existing_behavior(self):
        await self.run_flow(self.update())
        self.assertEqual(self.reply.await_count, 1)
        self.assertEqual(self.rows(), [])
        mocked = await self.run_flow(self.update(message_id=12, text=None,
            photo=[dict(file_id='PRIVATE_FILE', file_unique_id='PRIVATE_ID', width=1, height=1)]))
        mocked.assert_not_called()
        self.assertEqual(self.reply.await_count, 1)
        self.assertEqual(self.rows(), [])
        self.assertNotIn('PRIVATE_', self.log.getvalue())

    def test_unknown_field_name_injection_is_counted_without_echo(self):
        app.log_message_field_diagnostic(SimpleNamespace(message_id=7801,
            api_kwargs={'https://PRIVATE_URL\nsecret=PRIVATE_TOKEN': 'PRIVATE_VALUE'}))
        self.assertIn('unknown_field_count=1', self.log.getvalue())
        self.assertNotIn('PRIVATE_', self.log.getvalue())


if __name__ == '__main__':
    unittest.main()
