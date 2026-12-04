"""Offline tests; mock API calls and never load .env or private config."""
import asyncio
import io
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from telegram import Update, Message, MessageEntity
from telegram.error import BadRequest, RetryAfter, TimedOut


class FlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'records.sqlite3'
        self.store = app.Store(self.db_path)
        self.cfg = dict(chat_id=-100123, thread_id=7, bot_id=123, api_key='test-only',
                        store=self.store, rate_limit=app.RateLimit(),
                        labels={'header_1': '📢 Notice', 'mark_1': '✅', 'mark_2': '💖'})
        self.context = SimpleNamespace(application=SimpleNamespace(bot_data=self.cfg))
        self.reply = AsyncMock(return_value=SimpleNamespace(message_id=900))
        self.reply_patch = patch.object(Message, 'reply_text', self.reply)
        self.reply_patch.start()
        self.log = io.StringIO()
        self.handler = logging.StreamHandler(self.log)
        app.LOGGER.addHandler(self.handler)
        app.LOGGER.setLevel(logging.INFO)

    def tearDown(self):
        self.reply_patch.stop()
        app.LOGGER.removeHandler(self.handler)
        self.store.close()
        self.tmp.cleanup()

    def update(self, **fields):
        message = dict(message_id=11, date=0, chat={'id': -100123, 'type': 'supergroup'},
                       message_thread_id=7, **{'from': {'id': 123, 'is_bot': True, 'first_name': 'Test', 'username': 'source_test_bot'}},
                       text='오늘 회의가 있습니다.')
        message.update(fields)
        return Update.de_json({'update_id': 1, 'message': message}, None)

    async def run_flow(self, update, translation='There is a meeting today.'):
        with patch.object(app, 'translate', return_value=translation) as mocked:
            await app.handle(update, self.context)
        return mocked

    def status(self):
        return self.store.db.execute('SELECT status FROM messages').fetchone()[0]

    async def test_matching_numeric_id_ignores_missing_or_changed_username(self):
        for index, username in enumerate((None, '', 'other_test_bot', 'SOURCE_TEST_BOT')):
            mocked = await self.run_flow(self.update(message_id=200+index, **{'from': dict(
                id=123, is_bot=True, first_name='Synthetic', username=username)}))
            mocked.assert_called_once()
        self.assertEqual(self.reply.call_count, 4)

    async def test_different_numeric_id_rejected_even_with_matching_username(self):
        for username in (None, 'source_test_bot'):
            mocked = await self.run_flow(self.update(**{'from': dict(
                id=987, is_bot=True, first_name='Synthetic', username=username)}))
            mocked.assert_not_called()
        self.reply.assert_not_called()
        self.assertFalse(self.store.contains(-100123, 11))

    async def test_numeric_id_match_cannot_bypass_other_security_checks(self):
        sender = dict(id=123, is_bot=True, first_name='Synthetic', username='source_test_bot')
        for fields in (dict(chat=dict(id=-100999, type='supergroup')),
                       dict(message_thread_id=999), dict(sender_chat=dict(id=-100123, type='supergroup')),
                       dict(chat=dict(id=-100123, type='private')), {'from': {**sender, 'is_bot': False}},
                       {'from': None}):
            mocked = await self.run_flow(self.update(**{**{'from': sender}, **fields}))
            mocked.assert_not_called()
        self.assertNotIn('status=processing', self.log.getvalue())
        self.assertFalse(self.store.contains(-100123, 11))

    async def test_formatting_text_translates_entire_string(self):
        for index, kind in enumerate(('bold', 'italic', 'underline', 'strikethrough')):
            with self.subTest(kind=kind):
                source = '오늘 회의가 있습니다.'
                mocked = await self.run_flow(self.update(message_id=100 + index, text=source,
                    entities=[dict(type=kind, offset=3, length=3)]))
                self.assertEqual(mocked.call_args.args[0], source)
                self.assertIsNone(self.reply.call_args.kwargs['entities'])

    async def test_formatting_caption_translates_entire_string(self):
        for index, kind in enumerate(('bold', 'italic', 'underline', 'strikethrough')):
            with self.subTest(kind=kind):
                source = '오늘 회의가 있습니다.'
                mocked = await self.run_flow(self.update(message_id=110 + index, text=None,
                    document=dict(file_id='synthetic', file_unique_id='synthetic'), caption=source,
                    caption_entities=[dict(type=kind, offset=3, length=3)]))
                self.assertEqual(mocked.call_args.args[0], source)
                self.assertIsNone(self.reply.call_args.kwargs['entities'])

    async def test_formatting_preserves_url_spoiler_and_custom_processing(self):
        url = 'https://example.org/notice'
        mocked = await self.run_flow(self.update(message_id=120, text='공지 ' + url,
            entities=[dict(type='bold', offset=0, length=3 + len(url)),
                      dict(type='url', offset=3, length=len(url))]), 'Notice __URL_0__')
        self.assertEqual(mocked.call_args.args[0], '공지 __URL_0__')
        self.assertEqual(self.reply.call_args.args[0], 'Notice ' + url)
        await self.run_flow(self.update(message_id=121, text='비밀 공지', entities=[
            dict(type='italic', offset=0, length=5), dict(type='spoiler', offset=0, length=2)]),
            '__SPOILER_START_0__Secret__SPOILER_END_0__ notice')
        self.assertEqual(self.reply.call_args.kwargs['entities'][0].type, 'spoiler')
        mocked = await self.run_flow(self.update(message_id=122, text='✅ 공지', entities=[
            dict(type='underline', offset=0, length=4),
            dict(type='custom_emoji', offset=0, length=1, custom_emoji_id='9000000000000000007')]))
        self.assertEqual(mocked.call_args.args[0], '✅ 공지')

    async def test_semantic_entities_still_skip_even_with_formatting(self):
        for kind in ('code', 'pre', 'text_mention'):
            entity = dict(type=kind, offset=0, length=2)
            if kind == 'text_link':
                entity['url'] = 'https://example.org/private'
            if kind == 'text_mention':
                entity['user'] = dict(id=999, is_bot=False, first_name='Synthetic')
            mocked = await self.run_flow(self.update(entities=[
                dict(type='bold', offset=0, length=2), entity]))
            mocked.assert_not_called()
        self.reply.assert_not_called()
        self.assertFalse(self.store.contains(-100123, 11))

    async def test_text_reply_and_nested_reply_ignored(self):
        update = self.update(reply_to_message={'message_id': 5, 'date': 0,
                                'chat': {'id': -100123, 'type': 'supergroup'}, 'text': '이전 비밀 내용'})
        mocked = await self.run_flow(update)
        self.assertEqual(mocked.call_args.args[0], '오늘 회의가 있습니다.')
        args = self.reply.call_args
        self.assertTrue(args.kwargs['do_quote'])
        self.assertTrue(args.kwargs['disable_web_page_preview'])
        self.assertEqual(self.status(), 'sent')

    async def test_each_allowlist_mismatch_and_human_forward_are_silent(self):
        cases = [dict(chat={'id': -100124, 'type': 'supergroup'}), dict(message_thread_id=8),
                 {'from': {'id': 124, 'is_bot': True, 'first_name': 'Test'}},
                 {'from': {'id': 123, 'is_bot': False, 'first_name': 'Test'}},
                 dict(sender_chat={'id': -100123, 'type': 'supergroup'}),
                 dict(chat={'id': -100123, 'type': 'private'})]
        for case in cases:
            mocked = await self.run_flow(self.update(**case))
            mocked.assert_not_called()
        self.reply.assert_not_called()
        self.assertNotIn('status=processing', self.log.getvalue())

    async def test_urls_and_ordinary_emoji(self):
        url = 'https://example.org/notice?ref=team&lang=ko'
        update = self.update(text='📢 공지\n' + url)
        mocked = await self.run_flow(update, '📢 Notice\n__URL_0__')
        self.assertIn('__URL_0__', mocked.call_args.args[0])
        self.assertEqual(self.reply.call_args.args[0], '📢 Notice\n' + url)

    async def test_captionless_album_and_whitespace_media_skip_without_ledger(self):
        media = [dict(photo=[dict(file_id='test', file_unique_id='test', width=1, height=1)]),
                 dict(video=dict(file_id='test', file_unique_id='test', width=1, height=1, duration=1)),
                 dict(document=dict(file_id='test', file_unique_id='test')),
                 dict(animation=dict(file_id='test', file_unique_id='test', width=1, height=1, duration=1))]
        for item in media:
            for caption in (None, '', '  \n\t '):
                update = self.update(text=None, caption=caption, media_group_id='synthetic-album', **item)
                self.assertEqual(app.message_skip_reason(update.message), app.SkipReason('caption_missing'))
                mocked = await self.run_flow(update)
                mocked.assert_not_called()
        self.reply.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertNotIn('status=processing', self.log.getvalue())

    async def test_all_caption_media_and_captionless_skip(self):
        media = [{'photo': [{'file_id': 'test', 'file_unique_id': 'test', 'width': 1, 'height': 1}]},
                 {'video': {'file_id': 'test', 'file_unique_id': 'test', 'width': 1, 'height': 1, 'duration': 1}},
                 {'document': {'file_id': 'test', 'file_unique_id': 'test'}}]
        for i, item in enumerate(media):
            mocked = await self.run_flow(self.update(message_id=20+i, text=None, caption='새 공지', **item))
            self.assertEqual(mocked.call_args.args[0], '새 공지')
            mocked = await self.run_flow(self.update(message_id=30+i, text=None, **item))
            mocked.assert_not_called()
        self.assertEqual(self.reply.call_count, 3)

    async def test_spoiler_utf16(self):
        update = self.update(text='😀 비밀 내용', entities=[{'type': 'spoiler', 'offset': 3, 'length': 5}])
        await self.run_flow(update, '😀 __SPOILER_START_0__hidden words__SPOILER_END_0__')
        self.assertEqual(self.reply.call_args.args[0], '😀 hidden words')
        entity = self.reply.call_args.kwargs['entities'][0]
        self.assertEqual((entity.offset, entity.length), (3, 12))

    async def test_poll_and_quiz_keep_order_and_do_not_solve(self):
        for i, kind in enumerate(('regular', 'quiz')):
            poll = dict(id=str(i), type=kind, question='회의 시간?', options=[{'text':'6시','voter_count':0,'persistent_id':'a'},
                        {'text':'7시','voter_count':0,'persistent_id':'b'}], total_voter_count=0, is_closed=False,
                        is_anonymous=True, allows_multiple_answers=False, allows_revoting=False, members_only=False)
            with patch.object(app, 'translate', return_value=json.dumps({'question':'Meeting time?',
                        'options':['6 PM','7 PM']})) as mocked:
                await app.handle(self.update(message_id=40+i, text=None, poll=poll), self.context)
                self.assertEqual(self.reply.call_args.args[0], 'Meeting time?\n1. 6 PM\n2. 7 PM')
                if kind == 'quiz':
                    self.assertIn('Do not solve', mocked.call_args.args[2])
                    self.assertNotIn('correct', mocked.call_args.args[0])

    async def test_custom_header_mark_and_unknown(self):
        fallback = '😀' * 6
        entities = [dict(type='custom_emoji', offset=i*2, length=2, custom_emoji_id=key)
                    for i, key in enumerate(app.NOTICE_HEADER_IDS)]
        entities += [dict(type='custom_emoji', offset=13, length=1, custom_emoji_id='9000000000000000007'),
                     dict(type='custom_emoji', offset=15, length=2, custom_emoji_id='unknown')]
        mocked = await self.run_flow(self.update(text=fallback+' ✅ 😀 오늘 공지', entities=entities))
        source = mocked.call_args.args[0]
        self.assertIn('📢 Notice', source)
        self.assertIn('✅', source)
        self.assertNotIn('😀', source)

    async def test_missing_private_label_fails_closed(self):
        self.cfg['labels'] = {}
        mocked = await self.run_flow(self.update(text='✅ 공지', entities=[dict(type='custom_emoji',
                            offset=0, length=1, custom_emoji_id='9000000000000000007')]))
        mocked.assert_not_called()
        self.reply.assert_not_called()
        self.assertEqual(self.status(), 'failed')

    async def test_restart_prevents_duplicate_reply(self):
        await self.run_flow(self.update())
        self.store.close()
        self.store = app.Store(self.db_path)
        self.cfg['store'] = self.store
        mocked = await self.run_flow(self.update())
        mocked.assert_not_called()
        self.assertEqual(self.reply.call_count, 1)
        self.assertEqual([r[1] for r in self.store.db.execute('PRAGMA table_info(messages)')],
                         ['chat_id','source_message_id','translated_message_id','status','created_at'])

    async def test_gemini_transient_retry_once_and_permanent_no_retry(self):
        with (patch.object(app, 'translate', side_effect=[app.ApiFailure(503), 'Meeting today']) as mocked,
              patch.object(app.asyncio, 'sleep', new_callable=AsyncMock)):
            await app.handle(self.update(), self.context)
            self.assertEqual(mocked.call_count, 2)
        with patch.object(app, 'translate', side_effect=app.ApiFailure(400)) as mocked:
            await app.handle(self.update(message_id=12), self.context)
            self.assertEqual(mocked.call_count, 1)

    async def test_exhausted_retry_records_failure_without_input(self):
        with (patch.object(app, 'translate', side_effect=app.ApiFailure(503)) as mocked,
              patch.object(app.asyncio, 'sleep', new_callable=AsyncMock)):
            await app.handle(self.update(), self.context)
            self.assertEqual(mocked.call_count, 2)
        self.assertEqual(self.status(), 'failed')
        self.reply.assert_not_called()
        self.assertNotIn('오늘', self.log.getvalue())
        content = str(self.store.db.execute('SELECT * FROM messages').fetchall())
        self.assertNotIn('오늘', content)
        self.assertNotIn('test-only', content)

    async def test_send_retry_and_ambiguous_timeout(self):
        self.reply.side_effect = [RetryAfter(1), SimpleNamespace(message_id=900)]
        with patch.object(app.asyncio, 'sleep', new_callable=AsyncMock):
            await self.run_flow(self.update())
        self.assertEqual(self.reply.call_count, 2)
        self.reply.reset_mock()
        self.reply.side_effect = TimedOut('private input must never be logged')
        await self.run_flow(self.update(message_id=12))
        self.assertEqual(self.reply.call_count, 1)
        self.assertEqual(self.store.db.execute('SELECT status FROM messages WHERE source_message_id=12').fetchone()[0], 'uncertain')
        self.assertNotIn('private input', self.log.getvalue())

    async def test_long_reply_all_parts_reply_to_original(self):
        text = ('Paragraph 😀\n\n' * 500) + 'End'
        await self.run_flow(self.update(), text)
        parts = [call.args[0] for call in self.reply.call_args_list]
        self.assertGreater(len(parts), 1)
        self.assertEqual(''.join(parts), text)
        self.assertTrue(all(len(p.encode('utf-16-le'))//2 <= 4096 for p in parts))
        self.assertTrue(all(c.kwargs['do_quote'] for c in self.reply.call_args_list))

    async def test_partial_reply_failure_does_not_resend(self):
        self.reply.side_effect = [SimpleNamespace(message_id=900), BadRequest('private url')]
        await self.run_flow(self.update(), 'word\n\n' * 1500)
        self.assertEqual(self.status(), 'partial')
        mocked = await self.run_flow(self.update())
        mocked.assert_not_called()
        self.assertNotIn('private url', self.log.getvalue())

    async def test_rate_limit_and_window_expiry(self):
        with patch.object(app.time, 'monotonic', return_value=0):
            for _ in range(30):
                self.assertTrue(self.cfg['rate_limit'].allow())
            mocked = await self.run_flow(self.update())
            mocked.assert_not_called()
            self.assertEqual(self.status(), 'rate_limited')
        with patch.object(app.time, 'monotonic', return_value=61):
            self.assertTrue(self.cfg['rate_limit'].allow())

    async def test_unsupported_and_malformed_entities_skip(self):
        cases = [dict(text=None, sticker={'file_id':'test','file_unique_id':'test','type':'regular',
                 'width':1,'height':1,'is_animated':False,'is_video':False}),
                 dict(text='영어', entities=[{'type':'code','offset':0,'length':2}]),
                 dict(entities=[{'type':'spoiler','offset':-1,'length':2}])]
        for item in cases:
            mocked = await self.run_flow(self.update(**item))
            mocked.assert_not_called()
        self.reply.assert_not_called()

    async def test_changed_markers_never_publish(self):
        await self.run_flow(self.update(text='공지 https://example.org'), 'Notice without marker')
        self.reply.assert_not_called()
        self.assertEqual(self.status(), 'failed')

    async def test_crash_sending_recovers_as_uncertain(self):
        self.store.claim(-100123, 11)
        self.store.finish(-100123, 11, 'sending')
        self.store.close()
        self.store = app.Store(self.db_path)
        self.cfg['store'] = self.store
        mocked = await self.run_flow(self.update())
        mocked.assert_not_called()
        self.assertEqual(self.status(), 'uncertain')


class UtilityTests(unittest.TestCase):
    def test_spoiler_split_preserves_hidden_segments(self):
        text = '😀' * 5000
        parts = app.split_reply(text, [MessageEntity('spoiler', 3, 9990)])
        self.assertEqual(''.join(p for p, _ in parts), text)
        self.assertEqual(sum(e.length for _, es in parts for e in es), 9990)

    def test_split_does_not_cut_url(self):
        url = 'https://example.org/path?ref=test'
        text = 'A' * 4090 + ' ' + url
        parts = app.split_reply(text, [])
        self.assertEqual(''.join(p for p, _ in parts), text)
        self.assertIn(url, parts[-1][0])

    def test_invalid_private_config_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / 'labels.json'
            p.write_text('{"header_1":""}')
            with self.assertRaises(ValueError):
                app.load_labels(p)

    def test_source_reserved_markers_rejected(self):
        with self.assertRaises(ValueError):
            app.mask_urls('공지 __URL_0__', ())
        with self.assertRaises(ValueError):
            app.mask_spoilers('공지 __SPOILER_START_0__', ())

    def test_dependency_logging_suppressed(self):
        app.configure_logging('DEBUG')
        self.assertFalse(app.LOGGER.propagate)
        for name in ('httpx', 'telegram.ext.Application'):
            self.assertTrue(logging.getLogger(name).disabled)


class ProductionConfigTests(unittest.TestCase):
    def env(self):
        return dict(TELEGRAM_BOT_TOKEN='synthetic-token', GEMINI_API_KEY='synthetic-key',
                    TARGET_CHAT_ID='-100123', TARGET_THREAD_ID='7', TARGET_BOT_ID='9000000010')

    def test_startup_loads_positive_integer_numeric_bot_id(self):
        builder = MagicMock()
        builder.token.return_value = builder
        builder.concurrent_updates.return_value = builder
        builder.post_shutdown.return_value = builder
        application = builder.build.return_value
        application.bot_data = {}
        with patch.dict(os.environ, self.env(), clear=True), patch.object(app, 'configure_logging'), patch.object(
                app, 'Store'), patch.object(app, 'preflight_labels', return_value={}), patch.object(
                app.Application, 'builder', return_value=builder), patch.object(app, 'preflight_data_directory'), patch.object(app, 'log_status'):
            app.main()
        self.assertEqual(application.bot_data['bot_id'], 9000000010)
        self.assertIsInstance(application.bot_data['bot_id'], int)
        self.assertNotIn('bot_username', application.bot_data)
        application.run_polling.assert_called_once()

    def test_missing_empty_or_invalid_numeric_id_fails_before_db_or_network(self):
        for value in (None, '', '0', '-1', '1.5', 'invalid'):
            env = self.env()
            if value is None:
                del env['TARGET_BOT_ID']
            else:
                env['TARGET_BOT_ID'] = value
            with patch.dict(os.environ, env, clear=True), patch.object(app, 'configure_logging'), patch.object(
                    app, 'Store') as store, patch.object(app.Application, 'builder') as builder, patch.object(
                    app, 'log_status'):
                with self.assertRaises(SystemExit):
                    app.main()
                store.assert_not_called()
                builder.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
