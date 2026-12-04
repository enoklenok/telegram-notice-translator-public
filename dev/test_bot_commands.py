"""Offline command preservation with synthetic messages and mocked APIs."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression


class CommandTests(unittest.IsolatedAsyncioTestCase):
    setUp = regression.FlowTests.setUp
    tearDown = regression.FlowTests.tearDown
    update = regression.FlowTests.update
    run_flow = regression.FlowTests.run_flow
    status = regression.FlowTests.status

    def entity(self, text, token, kind='bot_command'):
        start = text.index(token)
        return dict(type=kind, offset=len(text[:start].encode('utf-16-le')) // 2,
                    length=len(token.encode('utf-16-le')) // 2)

    async def test_text_and_caption(self):
        text = '자세한 내용은 /notice 를 확인해주세요.'
        for index, caption in enumerate((False, True)):
            with self.subTest(caption=caption):
                fields = dict(message_id=100 + index, text=text, entities=[self.entity(text, '/notice')])
                if caption:
                    fields.update(text=None, entities=[], caption=text,
                                  caption_entities=[self.entity(text, '/notice')],
                                  document=dict(file_id='test', file_unique_id='test'))
                mocked = await self.run_flow(self.update(**fields), 'Please check __BOT_COMMAND_0__ for more information.')
                self.assertNotIn('/notice', mocked.call_args.args[0])
                self.assertIn('__BOT_COMMAND_0__', mocked.call_args.args[0])
                self.assertEqual(self.reply.call_args.args[0], 'Please check /notice for more information.')

    async def test_multiple_commands_preserve_exact_case_order_and_repetition(self):
        text = '공지 /Notice@ExampleBot 와 /help 그리고 /Notice@ExampleBot'
        tokens = ['/Notice@ExampleBot', '/help', '/Notice@ExampleBot']
        entities, start = [], 0
        for token in tokens:
            at = text.index(token, start)
            entities.append(dict(type='bot_command', offset=at, length=len(token)))
            start = at + len(token)
        await self.run_flow(self.update(text=text, entities=entities[::-1]),
                            'Notice __BOT_COMMAND_0__ and __BOT_COMMAND_1__ then __BOT_COMMAND_2__')
        self.assertEqual(self.reply.call_args.args[0], 'Notice /Notice@ExampleBot and /help then /Notice@ExampleBot')

    async def test_url_before_and_after_command_utf16(self):
        text = '😀 공지 https://example.org/a /notice https://example.org/b'
        entities = [self.entity(text, '/notice'), self.entity(text, 'https://example.org/a', 'url'),
                    self.entity(text, 'https://example.org/b', 'url')]
        mocked = await self.run_flow(self.update(text=text, entities=entities),
                                    '😀 Notice __URL_0__ __BOT_COMMAND_0__ __URL_1__')
        self.assertEqual(mocked.call_args.args[0], '😀 공지 __URL_0__ __BOT_COMMAND_0__ __URL_1__')
        self.assertEqual(self.reply.call_args.args[0], '😀 Notice https://example.org/a /notice https://example.org/b')

    async def test_spoiler_contains_command_and_follows_another_command(self):
        text = '😀 공지 /help 비밀 /notice'
        entities = [self.entity(text, '/help'), self.entity(text, '/notice'),
                    self.entity(text, '비밀 /notice', 'spoiler')]
        await self.run_flow(self.update(text=text, entities=entities),
                            '😀 Notice __BOT_COMMAND_0__ __SPOILER_START_0__secret __BOT_COMMAND_1____SPOILER_END_0__')
        self.assertEqual(self.reply.call_args.args[0], '😀 Notice /help secret /notice')
        entity = self.reply.call_args.kwargs['entities'][0]
        raw = self.reply.call_args.args[0].encode('utf-16-le')
        self.assertEqual(raw[entity.offset*2:(entity.offset+entity.length)*2].decode('utf-16-le'), 'secret /notice')

    async def test_custom_emoji_before_and_after_commands(self):
        text = '✅ 공지 /notice ✅ /help'
        entities = [self.entity(text, '/notice'), self.entity(text, '/help')]
        for offset in (0, text.rindex('✅')):
            entities.append(dict(type='custom_emoji', offset=offset, length=1,
                                 custom_emoji_id='9000000000000000007'))
        self.cfg['labels']['mark_1'] = 'Synthetic mark'
        mocked = await self.run_flow(self.update(text=text, entities=entities),
                                    'Mark notice __BOT_COMMAND_0__ mark __BOT_COMMAND_1__')
        self.assertEqual(mocked.call_args.args[0], 'Synthetic mark 공지 __BOT_COMMAND_0__ Synthetic mark __BOT_COMMAND_1__')
        self.assertEqual(self.reply.call_args.args[0], 'Mark notice /notice mark /help')

    async def test_changed_missing_duplicate_or_reordered_markers_fail_closed(self):
        text = '공지 /notice /help'
        for index, output in enumerate(('Notice', '__BOT_COMMAND_1__ __BOT_COMMAND_0__',
                                        '__BOT_COMMAND_0__ __BOT_COMMAND_0__', '__BOT_COMMAND_9__')):
            await self.run_flow(self.update(message_id=120+index, text=text,
                entities=[self.entity(text, '/notice'), self.entity(text, '/help')]), output)
        self.reply.assert_not_called()
        self.assertTrue(all(row[0] == 'failed' for row in self.store.db.execute('SELECT status FROM messages')))
        self.assertNotIn('/notice', self.log.getvalue())

    async def test_reserved_source_and_overlapping_entities_fail_closed(self):
        text = '공지 /notice'
        cases = [dict(text=text + ' __BOT_COMMAND_0__', entities=[self.entity(text, '/notice')]),
                 dict(text=text, entities=[self.entity(text, '/notice'),
                                          dict(type='spoiler', offset=4, length=2)]),
                 dict(text=text, entities=[self.entity(text, '/notice'), self.entity(text, '/notice')])]
        for index, fields in enumerate(cases):
            mocked = await self.run_flow(self.update(message_id=130+index, **fields))
            mocked.assert_not_called()
        self.reply.assert_not_called()

    def test_marker_collision_in_labels_rejected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'synthetic.json'
            path.write_text('{"mark_1":"__BOT_COMMAND_0__"}')
            with self.assertRaises(ValueError):
                app.load_labels(path)


if __name__ == '__main__':
    unittest.main(verbosity=2)
