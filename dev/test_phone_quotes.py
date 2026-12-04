"""Offline quote formatting and phone literal protection tests."""
import sys
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression
from dev import test_bot_commands as command_tests


class PhoneQuoteTests(unittest.IsolatedAsyncioTestCase):
    setUp = regression.FlowTests.setUp
    tearDown = regression.FlowTests.tearDown
    update = regression.FlowTests.update
    run_flow = regression.FlowTests.run_flow
    entity = command_tests.CommandTests.entity

    async def test_both_quote_types_in_text_and_caption(self):
        for index, (kind, caption) in enumerate((
                ('blockquote', False), ('blockquote', True),
                ('expandable_blockquote', False), ('expandable_blockquote', True))):
            with self.subTest(kind=kind, caption=caption):
                text = '전체 공지 내용'
                entity = self.entity(text, '공지', kind)
                fields = dict(message_id=100+index, text=text, entities=[entity])
                if caption:
                    fields.update(text=None, entities=[], caption=text, caption_entities=[entity],
                                  document=dict(file_id='synthetic', file_unique_id='synthetic'))
                mocked = await self.run_flow(self.update(**fields), 'Full notice content')
                self.assertEqual(mocked.call_args.args[0], text)
                self.assertEqual(self.reply.call_args.args[0], 'Full notice content')
                self.assertIsNone(self.reply.call_args.kwargs['entities'])

    async def test_phone_text_and_caption(self):
        for index, caption in enumerate((False, True)):
            text = '문의: 010-0000-0000'
            entity = self.entity(text, '010-0000-0000', 'phone_number')
            fields = dict(message_id=110+index, text=text, entities=[entity])
            if caption:
                fields.update(text=None, entities=[], caption=text, caption_entities=[entity],
                              document=dict(file_id='synthetic', file_unique_id='synthetic'))
            mocked = await self.run_flow(self.update(**fields), 'Contact: __PHONE_NUMBER_0__')
            self.assertEqual(mocked.call_args.args[0], '문의: __PHONE_NUMBER_0__')
            self.assertEqual(self.reply.call_args.args[0], 'Contact: 010-0000-0000')
            self.assertIsNone(self.reply.call_args.kwargs['entities'])

    async def test_multiple_phone_numbers_exact_order_content_and_repeats(self):
        text = '문의 +82 (10) 1234-5678 또는 02-000-0000 다시 02-000-0000'
        entities, start = [], 0
        for token in ('+82 (10) 1234-5678', '02-000-0000', '02-000-0000'):
            at = text.index(token, start)
            entities.append(dict(type='phone_number', offset=at, length=len(token)))
            start = at+len(token)
        mocked = await self.run_flow(self.update(text=text, entities=entities[::-1]),
            'Contact __PHONE_NUMBER_0__ or __PHONE_NUMBER_1__ again __PHONE_NUMBER_2__')
        self.assertNotIn('1234', mocked.call_args.args[0])
        self.assertEqual(self.reply.call_args.args[0],
                         'Contact +82 (10) 1234-5678 or 02-000-0000 again 02-000-0000')

    async def test_urls_commands_and_phones_with_utf16_offsets(self):
        text = '😀 문의 /notice 010-0000-0000 https://example.org /help 02-000-0000'
        entities = [self.entity(text, '/notice'), self.entity(text, '/help'),
                    self.entity(text, '010-0000-0000', 'phone_number'),
                    self.entity(text, '02-000-0000', 'phone_number'),
                    self.entity(text, 'https://example.org', 'url')]
        mocked = await self.run_flow(self.update(text=text, entities=entities),
            '😀 Contact __BOT_COMMAND_0__ __PHONE_NUMBER_0__ __URL_0__ __BOT_COMMAND_1__ __PHONE_NUMBER_1__')
        self.assertEqual(mocked.call_args.args[0],
            '😀 문의 __BOT_COMMAND_0__ __PHONE_NUMBER_0__ __URL_0__ __BOT_COMMAND_1__ __PHONE_NUMBER_1__')
        self.assertEqual(self.reply.call_args.args[0],
                         '😀 Contact /notice 010-0000-0000 https://example.org /help 02-000-0000')

    async def test_spoiler_contains_phone_and_command_after_phone(self):
        text = '😀 문의 02-000-0000 비밀 010-0000-0000 /notice'
        entities = [self.entity(text, '02-000-0000', 'phone_number'),
                    self.entity(text, '010-0000-0000', 'phone_number'), self.entity(text, '/notice'),
                    self.entity(text, '비밀 010-0000-0000 /notice', 'spoiler')]
        await self.run_flow(self.update(text=text, entities=entities),
            '😀 Contact __PHONE_NUMBER_0__ __SPOILER_START_0__secret __PHONE_NUMBER_1__ __BOT_COMMAND_0____SPOILER_END_0__')
        text = self.reply.call_args.args[0]
        entity = self.reply.call_args.kwargs['entities'][0]
        self.assertEqual(text.encode('utf-16-le')[entity.offset*2:(entity.offset+entity.length)*2].decode('utf-16-le'),
                         'secret 010-0000-0000 /notice')

    async def test_custom_emoji_before_and_after_phone(self):
        text = '✅ 문의 010-0000-0000 ✅'
        entities = [self.entity(text, '010-0000-0000', 'phone_number')]
        for offset in (0, len(text)-1):
            entities.append(dict(type='custom_emoji', offset=offset, length=1,
                                 custom_emoji_id='9000000000000000007'))
        self.cfg['labels']['mark_1'] = 'Synthetic mark'
        mocked = await self.run_flow(self.update(text=text, entities=entities), 'Contact __PHONE_NUMBER_0__')
        self.assertEqual(mocked.call_args.args[0], 'Synthetic mark 문의 __PHONE_NUMBER_0__ Synthetic mark')
        self.assertEqual(self.reply.call_args.args[0], 'Contact 010-0000-0000')

    async def test_missing_changed_reordered_and_duplicate_placeholders_fail_closed(self):
        text = '문의 010-0000-0000 02-000-0000'
        for index, output in enumerate(('Contact', '__PHONE_NUMBER_9__',
                '__PHONE_NUMBER_1__ __PHONE_NUMBER_0__', '__PHONE_NUMBER_0__ __PHONE_NUMBER_0__')):
            await self.run_flow(self.update(message_id=120+index, text=text, entities=[
                self.entity(text, '010-0000-0000', 'phone_number'),
                self.entity(text, '02-000-0000', 'phone_number')]), output)
        self.reply.assert_not_called()
        self.assertTrue(all(row[0] == 'failed' for row in self.store.db.execute('SELECT status FROM messages')))
        self.assertNotIn('010-0000-0000', self.log.getvalue())
        self.assertNotIn('02-000-0000', self.log.getvalue())

    async def test_reserved_marker_and_partial_spoiler_overlap_fail_closed(self):
        text = '문의 010-0000-0000'
        phone = self.entity(text, '010-0000-0000', 'phone_number')
        for index, fields in enumerate((
                dict(text=text+' __PHONE_NUMBER_0__', entities=[phone]),
                dict(text=text, entities=[phone, dict(type='spoiler', offset=4, length=2)]))):
            mocked = await self.run_flow(self.update(message_id=130+index, **fields))
            mocked.assert_not_called()
        self.reply.assert_not_called()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'synthetic.json'
            path.write_text('{"mark_1":"__PHONE_NUMBER_0__"}')
            with self.assertRaises(ValueError):
                app.load_labels(path)


if __name__ == '__main__':
    unittest.main(verbosity=2)
