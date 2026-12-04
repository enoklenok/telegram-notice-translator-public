"""Offline hashtag preservation tests using synthetic text and temporary ledgers."""
import sys
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression
from dev import test_bot_commands as command_tests


class HashtagTests(unittest.IsolatedAsyncioTestCase):
    setUp = regression.FlowTests.setUp
    tearDown = regression.FlowTests.tearDown
    update = regression.FlowTests.update
    run_flow = regression.FlowTests.run_flow
    entity = command_tests.CommandTests.entity

    async def test_text_and_caption_english_hashtags(self):
        for index, (token, caption) in enumerate((('#NoticeTag', False), ('#NoticeTag', True),
                                                 ('#Notice_2026', False), ('#Notice_2026', True))):
            with self.subTest(token=token, caption=caption):
                text = '공지 확인 부탁드립니다. ' + token
                entity = self.entity(text, token, 'hashtag')
                fields = dict(message_id=100+index, text=text, entities=[entity])
                if caption:
                    fields.update(text=None, entities=[], caption=text, caption_entities=[entity],
                                  document=dict(file_id='synthetic', file_unique_id='synthetic'))
                mocked = await self.run_flow(self.update(**fields), 'Please check the announcement. __HASHTAG_0__')
                self.assertEqual(mocked.call_args.args[0], '공지 확인 부탁드립니다. __HASHTAG_0__')
                self.assertEqual(self.reply.call_args.args[0], 'Please check the announcement. ' + token)
                self.assertIsNone(self.reply.call_args.kwargs['entities'])

    async def test_korean_hashtags_translate_in_same_call_text_and_caption(self):
        for index, (token, english, caption) in enumerate((
                ('#주간회의', '#WeeklyMeeting', False), ('#카드뉴스', '#CardNews', False),
                ('#주간회의', '#WeeklyMeeting', True))):
            text = '공지 ' + token
            entity = self.entity(text, token, 'hashtag')
            fields = dict(message_id=200+index, text=text, entities=[entity])
            if caption:
                fields.update(text=None, entities=[], caption=text, caption_entities=[entity],
                              photo=[dict(file_id='test', file_unique_id='test', width=1, height=1)])
            mocked = await self.run_flow(self.update(**fields),
                'Notice __HASHTAG_START_0__'+english+'__HASHTAG_END_0__')
            mocked.assert_called_once()
            self.assertEqual(mocked.call_args.args[0], '공지 __HASHTAG_START_0__'+token+'__HASHTAG_END_0__')
            self.assertEqual(self.reply.call_args.args[0], 'Notice '+english)
            self.assertNotIn(' ', self.reply.call_args.args[0].split()[-1])

    async def test_mixed_hashtag_order_numeric_english_and_spoiler(self):
        text = '공지 #주간회의 #123456 #카드뉴스 #DEMO'
        tokens = ('#주간회의', '#123456', '#카드뉴스', '#DEMO')
        entities = [self.entity(text, token, 'hashtag') for token in tokens]
        entities.append(self.entity(text, '#주간회의 #123456 #카드뉴스 #DEMO', 'spoiler'))
        await self.run_flow(self.update(text=text, entities=entities),
            'Notice __SPOILER_START_0____HASHTAG_START_0__#WeeklyMeeting__HASHTAG_END_0__ '
            '__HASHTAG_1__ __HASHTAG_START_2__#CardNews__HASHTAG_END_2__ __HASHTAG_3____SPOILER_END_0__')
        self.assertEqual(self.reply.call_args.args[0], 'Notice #WeeklyMeeting #123456 #CardNews #DEMO')
        entity = self.reply.call_args.kwargs['entities'][0]
        self.assertEqual(entity.length, len('#WeeklyMeeting #123456 #CardNews #DEMO'))

    async def test_korean_hashtag_with_other_literals_and_url_fragment(self):
        text = '공지 #주간회의 @example_user /notice 010-0000-0000 https://example.org/#section'
        entities = [self.entity(text, '#주간회의', 'hashtag'), self.entity(text, '@example_user', 'mention'),
                    self.entity(text, '/notice'), self.entity(text, '010-0000-0000', 'phone_number'),
                    self.entity(text, 'https://example.org/#section', 'url')]
        await self.run_flow(self.update(text=text, entities=entities),
            'Notice __HASHTAG_START_0__#WeeklyMeeting__HASHTAG_END_0__ __MENTION_0__ __BOT_COMMAND_0__ __PHONE_NUMBER_0__ __URL_0__')
        self.assertEqual(self.reply.call_args.args[0], text.replace('공지', 'Notice').replace('#주간회의', '#WeeklyMeeting'))

    async def test_korean_hashtag_with_custom_emoji_and_formatting(self):
        text = '✅ 공지 #카드뉴스 ✅'
        entities = [self.entity(text, '#카드뉴스', 'hashtag'), self.entity(text, '공지 #카드뉴스', 'bold')]
        for offset in (0, len(text)-1):
            entities.append(dict(type='custom_emoji', offset=offset, length=1,
                                 custom_emoji_id='9000000000000000007'))
        self.cfg['labels']['mark_1'] = 'Synthetic mark'
        mocked = await self.run_flow(self.update(text=text, entities=entities),
            'Notice __HASHTAG_START_0__#CardNews__HASHTAG_END_0__')
        self.assertEqual(mocked.call_args.args[0],
            'Synthetic mark 공지 __HASHTAG_START_0__#카드뉴스__HASHTAG_END_0__ Synthetic mark')
        self.assertEqual(self.reply.call_args.args[0], 'Notice #CardNews')

    async def test_invalid_translated_hashtags_never_send(self):
        text = '공지 #주간회의 #카드뉴스'
        first = '__HASHTAG_START_0__#WeeklyMeeting__HASHTAG_END_0__'
        second = '__HASHTAG_START_1__#CardNews__HASHTAG_END_1__'
        outputs = [first, first+' '+second+' #Extra', second+' '+first, first+' '+first,
                   first.replace('#WeeklyMeeting', '#Sunday Service')+' '+second,
                   first.replace('#WeeklyMeeting', 'SundayService')+' '+second,
                   first.replace('#WeeklyMeeting', '#WeeklyMeeting #Extra')+' '+second]
        for index, output in enumerate(outputs):
            await self.run_flow(self.update(message_id=220+index, text=text, entities=[
                self.entity(text, '#주간회의', 'hashtag'), self.entity(text, '#카드뉴스', 'hashtag')]), output)
        self.reply.assert_not_called()
        self.assertTrue(all(row[0] == 'failed' for row in self.store.db.execute('SELECT status FROM messages')))

    async def test_multiple_hashtags_exact_order_content_and_repetition(self):
        text = '공지 #NoticeTag #Notice_2026 #NoticeTag'
        entities, start = [], 0
        for token in ('#NoticeTag', '#Notice_2026', '#NoticeTag'):
            at = text.index(token, start)
            entities.append(dict(type='hashtag', offset=at, length=len(token)))
            start = at+len(token)
        mocked = await self.run_flow(self.update(text=text, entities=entities[::-1]),
            'Notice __HASHTAG_0__ __HASHTAG_1__ __HASHTAG_2__')
        self.assertEqual(mocked.call_args.args[0], '공지 __HASHTAG_0__ __HASHTAG_1__ __HASHTAG_2__')
        self.assertEqual(self.reply.call_args.args[0], 'Notice #NoticeTag #Notice_2026 #NoticeTag')

    async def test_url_mention_command_phone_hashtags_combination_utf16(self):
        text = '😀 공지 #NoticeTag @example_user /notice 010-0000-0000 https://example.org #Notice_2026'
        entities = [self.entity(text, '#NoticeTag', 'hashtag'), self.entity(text, '#Notice_2026', 'hashtag'),
                    self.entity(text, '@example_user', 'mention'), self.entity(text, '/notice'),
                    self.entity(text, '010-0000-0000', 'phone_number'),
                    self.entity(text, 'https://example.org', 'url')]
        masked = '😀 공지 __HASHTAG_0__ __MENTION_0__ __BOT_COMMAND_0__ __PHONE_NUMBER_0__ __URL_0__ __HASHTAG_1__'
        mocked = await self.run_flow(self.update(text=text, entities=entities), masked.replace('공지', 'Notice'))
        self.assertEqual(mocked.call_args.args[0], masked)
        self.assertEqual(self.reply.call_args.args[0], text.replace('공지 ', 'Notice ', 1))

    async def test_spoiler_contains_hashtag_and_follows_other_literals(self):
        text = '😀 공지 /notice @example_user 010-0000-0000 #Notice 비밀 #NoticeTag'
        entities = [self.entity(text, '/notice'), self.entity(text, '@example_user', 'mention'),
                    self.entity(text, '010-0000-0000', 'phone_number'), self.entity(text, '#Notice', 'hashtag'),
                    self.entity(text, '#NoticeTag', 'hashtag'), self.entity(text, '비밀 #NoticeTag', 'spoiler')]
        await self.run_flow(self.update(text=text, entities=entities),
            '😀 Notice __BOT_COMMAND_0__ __MENTION_0__ __PHONE_NUMBER_0__ __HASHTAG_0__ __SPOILER_START_0__secret __HASHTAG_1____SPOILER_END_0__')
        text = self.reply.call_args.args[0]
        entity = self.reply.call_args.kwargs['entities'][0]
        self.assertEqual(text.encode('utf-16-le')[entity.offset*2:(entity.offset+entity.length)*2].decode('utf-16-le'),
                         'secret #NoticeTag')

    async def test_custom_emoji_and_formatting_with_hashtag(self):
        text = '✅ 공지 #NoticeTag ✅'
        entities = [self.entity(text, '#NoticeTag', 'hashtag'), self.entity(text, '공지 #NoticeTag', 'bold')]
        for offset in (0, len(text)-1):
            entities.append(dict(type='custom_emoji', offset=offset, length=1,
                                 custom_emoji_id='9000000000000000007'))
        self.cfg['labels']['mark_1'] = 'Synthetic mark'
        mocked = await self.run_flow(self.update(text=text, entities=entities), 'Notice __HASHTAG_0__')
        self.assertEqual(mocked.call_args.args[0], 'Synthetic mark 공지 __HASHTAG_0__ Synthetic mark')
        self.assertEqual(self.reply.call_args.args[0], 'Notice #NoticeTag')

    async def test_missing_changed_duplicate_reordered_markers_fail_closed(self):
        text = '공지 #NoticeTag #Notice'
        for index, output in enumerate(('Notice', '__HASHTAG_9__',
                '__HASHTAG_0__ __HASHTAG_0__', '__HASHTAG_1__ __HASHTAG_0__')):
            await self.run_flow(self.update(message_id=120+index, text=text, entities=[
                self.entity(text, '#NoticeTag', 'hashtag'), self.entity(text, '#Notice', 'hashtag')]), output)
        self.reply.assert_not_called()
        self.assertTrue(all(row[0] == 'failed' for row in self.store.db.execute('SELECT status FROM messages')))
        for token in ('#NoticeTag', '#Notice'):
            self.assertNotIn(token, self.log.getvalue())
            self.assertNotIn(token, str(self.store.db.execute('SELECT * FROM messages').fetchall()))

    async def test_reserved_marker_and_partial_overlap_fail_closed(self):
        text = '공지 #NoticeTag'
        entity = self.entity(text, '#NoticeTag', 'hashtag')
        for index, fields in enumerate((
                dict(text=text+' __HASHTAG_0__', entities=[entity]),
                dict(text=text, entities=[entity, dict(type='spoiler', offset=4, length=2)]))):
            mocked = await self.run_flow(self.update(message_id=130+index, **fields))
            mocked.assert_not_called()
        self.reply.assert_not_called()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'synthetic.json'
            path.write_text('{"mark_1":"__HASHTAG_0__"}')
            with self.assertRaises(ValueError):
                app.load_labels(path)

    async def test_unsupported_entities_remain_unsupported_with_hashtag(self):
        text = '공지 #NoticeTag'
        for kind in ('text_mention', 'code', 'pre'):
            entity = self.entity(text, '공지', kind)
            if kind == 'text_mention':
                entity['user'] = dict(id=999, is_bot=False, first_name='Synthetic')
            if kind == 'text_link':
                entity['url'] = 'https://example.org'
            update = self.update(text=text, entities=[self.entity(text, '#NoticeTag', 'hashtag'), entity])
            self.assertEqual(app.message_skip_reason(update.message), app.SkipReason('unsupported_entity', kind))
            mocked = await self.run_flow(update)
            mocked.assert_not_called()
        self.reply.assert_not_called()
        self.assertNotIn('status=processing', self.log.getvalue())


if __name__ == '__main__':
    unittest.main(verbosity=2)
