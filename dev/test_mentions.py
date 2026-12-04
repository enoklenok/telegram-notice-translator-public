"""Offline mention literal preservation; synthetic data only."""
import sys
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression
from dev import test_bot_commands as command_tests


class MentionTests(unittest.IsolatedAsyncioTestCase):
    setUp = regression.FlowTests.setUp
    tearDown = regression.FlowTests.tearDown
    update = regression.FlowTests.update
    run_flow = regression.FlowTests.run_flow
    entity = command_tests.CommandTests.entity

    async def test_text_and_caption(self):
        for index, caption in enumerate((False, True)):
            with self.subTest(caption=caption):
                text = '문의는 @example_user 에게 해주세요.'
                entity = self.entity(text, '@example_user', 'mention')
                fields = dict(message_id=100+index, text=text, entities=[entity])
                if caption:
                    fields.update(text=None, entities=[], caption=text, caption_entities=[entity],
                                  document=dict(file_id='synthetic', file_unique_id='synthetic'))
                mocked = await self.run_flow(self.update(**fields), 'Please contact __MENTION_0__.')
                self.assertEqual(mocked.call_args.args[0], '문의는 __MENTION_0__ 에게 해주세요.')
                self.assertEqual(self.reply.call_args.args[0], 'Please contact @example_user.')
                self.assertIsNone(self.reply.call_args.kwargs['entities'])

    async def test_multiple_mentions_exact_order_case_and_repetition(self):
        text = '문의 @Example_User 다음 @second_user 다시 @Example_User'
        entities, start = [], 0
        for token in ('@Example_User', '@second_user', '@Example_User'):
            at = text.index(token, start)
            entities.append(dict(type='mention', offset=at, length=len(token)))
            start = at+len(token)
        mocked = await self.run_flow(self.update(text=text, entities=entities[::-1]),
            'Contact __MENTION_0__ then __MENTION_1__ again __MENTION_2__')
        self.assertNotIn('@', mocked.call_args.args[0])
        self.assertEqual(self.reply.call_args.args[0],
                         'Contact @Example_User then @second_user again @Example_User')

    async def test_url_command_phone_mentions_combination_utf16(self):
        text = '😀 문의 @first_user /notice 010-0000-0000 https://example.org @second_user /help'
        entities = [self.entity(text, '@first_user', 'mention'), self.entity(text, '@second_user', 'mention'),
                    self.entity(text, '/notice'), self.entity(text, '/help'),
                    self.entity(text, '010-0000-0000', 'phone_number'),
                    self.entity(text, 'https://example.org', 'url')]
        masked = '😀 문의 __MENTION_0__ __BOT_COMMAND_0__ __PHONE_NUMBER_0__ __URL_0__ __MENTION_1__ __BOT_COMMAND_1__'
        mocked = await self.run_flow(self.update(text=text, entities=entities), masked.replace('문의', 'Contact'))
        self.assertEqual(mocked.call_args.args[0], masked)
        self.assertEqual(self.reply.call_args.args[0], text.replace('문의', 'Contact'))

    async def test_spoiler_contains_mention_after_other_literals(self):
        text = '😀 문의 /notice 010-0000-0000 @first_user 비밀 @second_user'
        entities = [self.entity(text, '/notice'), self.entity(text, '010-0000-0000', 'phone_number'),
                    self.entity(text, '@first_user', 'mention'), self.entity(text, '@second_user', 'mention'),
                    self.entity(text, '비밀 @second_user', 'spoiler')]
        await self.run_flow(self.update(text=text, entities=entities),
            '😀 Contact __BOT_COMMAND_0__ __PHONE_NUMBER_0__ __MENTION_0__ __SPOILER_START_0__secret __MENTION_1____SPOILER_END_0__')
        text = self.reply.call_args.args[0]
        entity = self.reply.call_args.kwargs['entities'][0]
        self.assertEqual(text.encode('utf-16-le')[entity.offset*2:(entity.offset+entity.length)*2].decode('utf-16-le'),
                         'secret @second_user')

    async def test_custom_emoji_before_and_after_mention(self):
        text = '✅ 문의 @example_user ✅'
        entities = [self.entity(text, '@example_user', 'mention')]
        for offset in (0, len(text)-1):
            entities.append(dict(type='custom_emoji', offset=offset, length=1,
                                 custom_emoji_id='9000000000000000007'))
        self.cfg['labels']['mark_1'] = 'Synthetic mark'
        mocked = await self.run_flow(self.update(text=text, entities=entities), 'Contact __MENTION_0__')
        self.assertEqual(mocked.call_args.args[0], 'Synthetic mark 문의 __MENTION_0__ Synthetic mark')
        self.assertEqual(self.reply.call_args.args[0], 'Contact @example_user')

    async def test_missing_changed_duplicate_reordered_markers_fail_closed(self):
        text = '문의 @first_user @second_user'
        for index, output in enumerate(('Contact', '__MENTION_9__',
                '__MENTION_0__ __MENTION_0__', '__MENTION_1__ __MENTION_0__')):
            await self.run_flow(self.update(message_id=120+index, text=text, entities=[
                self.entity(text, '@first_user', 'mention'), self.entity(text, '@second_user', 'mention')]), output)
        self.reply.assert_not_called()
        self.assertTrue(all(row[0] == 'failed' for row in self.store.db.execute('SELECT status FROM messages')))
        self.assertNotIn('@first_user', self.log.getvalue())
        self.assertNotIn('@second_user', self.log.getvalue())
        self.assertNotIn('@first_user', str(self.store.db.execute('SELECT * FROM messages').fetchall()))

    async def test_reserved_marker_and_partial_overlap_fail_closed(self):
        text = '문의 @example_user'
        entity = self.entity(text, '@example_user', 'mention')
        for index, fields in enumerate((
                dict(text=text+' __MENTION_0__', entities=[entity]),
                dict(text=text, entities=[entity, dict(type='spoiler', offset=4, length=2)]))):
            mocked = await self.run_flow(self.update(message_id=130+index, **fields))
            mocked.assert_not_called()
        self.reply.assert_not_called()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'synthetic.json'
            path.write_text('{"mark_1":"__MENTION_0__"}')
            with self.assertRaises(ValueError):
                app.load_labels(path)

    async def test_text_mention_remains_unsupported_with_mention(self):
        text = '문의 @example_user 담당자'
        entity = self.entity(text, '담당자', 'text_mention')
        entity['user'] = dict(id=999, is_bot=False, first_name='Synthetic')
        update = self.update(text=text, entities=[self.entity(text, '@example_user', 'mention'), entity])
        self.assertEqual(app.message_skip_reason(update.message), app.SkipReason('unsupported_entity', 'text_mention'))
        mocked = await self.run_flow(update)
        mocked.assert_not_called()
        self.reply.assert_not_called()
        self.assertNotIn('status=processing', self.log.getvalue())


if __name__ == '__main__':
    unittest.main(verbosity=2)
