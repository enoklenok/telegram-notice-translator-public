"""Rich Message synthetic fixtures; never read production payloads."""
import json
import sys
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
import rich_message as rich
from dev import test_regression as base

def table_response(text):
    """Encode expected translated pieces from a legacy marker fixture."""
    return json.dumps([{'id': i, 'text': part.strip()}
                       for i, part in enumerate(rich.TABLE_MARKER.split(text)) if part.strip()])


class RichTests(unittest.IsolatedAsyncioTestCase):
    setUp=base.FlowTests.setUp
    tearDown=base.FlowTests.tearDown
    update=base.FlowTests.update
    run_flow=base.FlowTests.run_flow
    def message(self,blocks,**kw):
        return self.update(text=None,rich_message=dict(blocks=blocks),**kw)
    async def test_heading_nested_quote_paragraph_reply_and_dedupe(self):
        update=self.message([dict(type='heading',size=1,text='공지 17년'),
            dict(type='blockquote',blocks=[dict(type='paragraph',text='인용')],credit='출처'),
            dict(type='paragraph',text='내용')],reply_to_message=dict(message_id=9,date=0,
                chat=dict(id=-100123,type='supergroup'),text='PRIVATE_REPLY'))
        mocked=await self.run_flow(update)
        self.assertEqual(mocked.call_args.args[0],'공지 17년\n\n인용\n출처\n\n내용')
        self.reply.assert_awaited_once()
        (await self.run_flow(update)).assert_not_called()
        self.assertNotIn('PRIVATE_REPLY',self.log.getvalue())
    async def test_nested_bold_spoiler(self):
        update=self.message([dict(type='paragraph',text=['공지 ',dict(type='bold',text=[
            dict(type='spoiler',text='비밀')])])])
        await self.run_flow(update,'Notice __SPOILER_START_0__secret__SPOILER_END_0__')
        self.assertEqual(self.reply.call_args.kwargs['entities'][0].type,'spoiler')
    async def test_custom_emoji_hyperlink(self):
        update=self.message([dict(type='paragraph',text=[dict(type='custom_emoji',
            custom_emoji_id='unknown',alternative_text='😀'),' 공지 ',
            dict(type='url',text='링크',url='https://example.invalid/private')])])
        mocked=await self.run_flow(update,'Notice __TEXT_LINK_START_0__link__TEXT_LINK_END_0__')
        self.assertNotIn('https://',mocked.call_args.args[0])
        self.assertEqual(self.reply.call_args.kwargs['entities'][0].url,'https://example.invalid/private')
    async def test_unknown_block_missing_data_no_partial_success(self):
        for block in (dict(type='photo',caption='PRIVATE'),dict(type='paragraph'),
                      dict(type='paragraph',text=dict(type='code',text='PRIVATE')),
                      dict(type='paragraph',text='한국어',future_content='PRIVATE')):
            mocked=await self.run_flow(self.message([dict(type='paragraph',text='공지'),block]))
            mocked.assert_not_called()
        self.reply.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0],0)
        self.assertIn('invalid_rich_message',self.log.getvalue())
        self.assertNotIn('PRIVATE',self.log.getvalue())
    def test_native_and_api_fallback(self):
        value=dict(blocks=[dict(type='paragraph',text='공지')])
        self.assertIs(rich.rich_content(SimpleNamespace(rich_message=value,api_kwargs={})),value)
        self.assertIs(rich.rich_content(SimpleNamespace(api_kwargs={'rich_message':value})),value)
    def test_list_labels_nested_order_and_newlines(self):
        value=dict(blocks=[dict(type='list',items=[dict(label='1.',blocks=[dict(type='paragraph',text='첫째')]),
            dict(label='2.',has_checkbox=True,is_checked=True,blocks=[dict(type='pullquote',text='둘째')])])])
        self.assertEqual(rich.extract(value)[0],'1. 첫째\n2. [x] 둘째')
    async def test_long_paragraphs_split(self):
        text='가'*5000
        await self.run_flow(self.message([dict(type='paragraph',text=text)]),'A'*5000)
        self.assertEqual(self.reply.await_count,2)
        self.assertEqual(''.join(c.args[0] for c in self.reply.call_args_list),'A'*5000)
    def test_depth_guard(self):
        text='공지'
        for _ in range(30): text=dict(type='bold',text=text)
        with self.assertRaises(rich.RichFailure):
            rich.extract(dict(blocks=[dict(type='paragraph',text=text)]))

from dev import test_secondary_delivery as user_tests

class RichUserOutboxTests(unittest.IsolatedAsyncioTestCase):
    setUp=user_tests.UserRouteTests.setUp
    tearDown=user_tests.UserRouteTests.tearDown
    update=user_tests.UserRouteTests.update
    user=user_tests.UserRouteTests.user
    run_route=user_tests.UserRouteTests.run_route
    async def test_topics_and_pending_reply_recovery(self):
        from secondary_outbox import Outbox
        from telegram.error import TimedOut
        self.user_cfg['thread_ids']=(7121,7122)
        self.engine.allowed_threads=(7121,7122)
        for i,topic in enumerate((7121,7122)):
            message=self.user(message_id=80+i,text=None,message_thread_id=topic,
                rich_message=dict(blocks=[dict(type='paragraph',text='새 공지')]))
            self.bot.send_message.side_effect=TimedOut('synthetic')
            (await self.run_route(message)).assert_called_once()
            (await self.run_route(message)).assert_not_called()
        engine=Outbox(self.user_store.db,self.key,app.LOGGER,reply_mode=True,
                      allowed_chat=-1009000000002,allowed_thread=(7121,7122))
        self.user_store.db.execute('UPDATE secondary_outbox SET next_attempt_at=0');self.user_store.db.commit()
        self.bot.send_message.side_effect=None
        self.bot.send_message.reset_mock()
        with patch.object(app,'translate') as translate:
            await engine.tick(self.bot)
            translate.assert_not_called()
        self.assertEqual([c.kwargs['message_thread_id'] for c in self.bot.send_message.call_args_list],[7121,7122])
        self.assertEqual([c.kwargs['reply_parameters'].message_id for c in self.bot.send_message.call_args_list],[80,81])


class RichV2Tests(unittest.IsolatedAsyncioTestCase):
    setUp = base.FlowTests.setUp
    tearDown = base.FlowTests.tearDown
    update = base.FlowTests.update
    run_flow = base.FlowTests.run_flow
    message = RichTests.message

    async def run_table_flow(self, update, translation):
        return await self.run_flow(update, table_response(translation))

    def table(self):
        return dict(type='table', caption='회의 일정', is_compact=True, cells=[
            [dict(text=dict(type='bold', text='회의'), is_header=True, rowspan=2),
             dict(text='안내', is_header=True, colspan=2)],
            [dict(text=['😀 ', dict(type='url', text='링크', url='https://example.invalid/resource')]),
             dict(text='7월 15일 20:30')]])

    async def test_7101_table_heading_paragraph_and_utf16(self):
        blocks = [dict(type='heading', size=1, text='제목'), self.table(),
                  dict(type='paragraph', text='본문')]
        source, _ = rich.extract(dict(blocks=blocks))
        translated = source.replace('제목', 'Title').replace(
            '회의 일정', 'Schedule').replace('회의', 'Meeting').replace('안내', 'Info').replace(
            '링크', '__TEXT_LINK_START_0__Link__TEXT_LINK_END_0__').replace(
            '7월 15일 20:30', 'Month 7 Day 15 20:30').replace('본문', 'Body')
        update = self.message(blocks, message_id=7101)
        mocked = await self.run_table_flow(update, translated)
        self.assertNotIn('example.invalid', mocked.call_args.args[0])
        text = self.reply.call_args.args[0]
        self.assertIn('R1C1–R2C1 (header): Meeting', text)
        self.assertIn('R1C2–R1C3 (header): Info', text)
        self.assertIn('R2C3: Month 7 Day 15 20:30', text)
        entity = self.reply.call_args.kwargs['entities'][0]
        self.assertEqual(entity.offset, rich.units(text[:text.index('Link')]))
        self.assertEqual(entity.url, 'https://example.invalid/resource')
        (await self.run_table_flow(update, translated)).assert_not_called()

    async def test_multiple_tables_long_notice(self):
        table = dict(type='table', cells=[[dict(text='공'*2100)]])
        blocks = [table, dict(type='paragraph', text='중간'), table]
        source, _ = rich.extract(dict(blocks=blocks))
        await self.run_table_flow(self.message(blocks), source.replace('공', 'A').replace('중간', 'Middle'))
        reply = ''.join(c.args[0] for c in self.reply.call_args_list)
        self.assertGreater(self.reply.await_count, 1)
        self.assertLess(reply.index('Table 1'), reply.index('Middle'))
        self.assertLess(reply.index('Middle'), reply.index('Table 2'))
        self.assertNotIn('__RICH_CELL', reply)

    async def test_table_cell_number_change_fails_before_reply(self):
        blocks = [dict(type='table', cells=[[dict(text='회의 12')]])]
        source, _ = rich.extract(dict(blocks=blocks))
        await self.run_table_flow(self.message(blocks), source.replace('회의 12', 'Meeting 99'))
        self.reply.assert_not_awaited()
        self.assertIn('rich_reason=table_cell_number_mismatch', self.log.getvalue())
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'failed')

    async def test_7102_gallery_footer_and_url_button(self):
        photo = [dict(file_id='PRIVATE_FILE_ID', file_unique_id='synthetic', width=10, height=10)]
        caption = dict(text='갤러리', credit='출처')
        blocks = [dict(type='collage', caption=caption, blocks=[
                      dict(type='photo', photo=photo),
                      dict(type='photo', photo=photo, caption=caption),
                      dict(type='photo', photo=photo, caption=dict(text='개별 사진'))]),
                  dict(type='slideshow', caption=dict(text='슬라이드'), blocks=[
                      dict(type='photo', photo=photo)]),
                  dict(type='paragraph', text='뉴스'),
                  dict(type='footer', text='하단'),
                  dict(type='buttons', buttons=[dict(text='자세히', url='https://example.invalid/news'),
                                                 dict(text='다음', callback_data='PRIVATE_CALLBACK')])]
        mocked = await self.run_flow(self.message(blocks, message_id=7102),
            'Gallery\nCredit\nIndividual image\nSlides\nNews\nFooter\n'
            '__TEXT_LINK_START_0__Read more__TEXT_LINK_END_0__\nNext')
        sent = mocked.call_args.args[0]
        self.assertEqual(sent.count('갤러리'), 1)
        for label in ('출처', '개별 사진', '슬라이드', '뉴스', '하단'):
            self.assertIn(label, sent)
        self.assertNotIn('PRIVATE_', sent + self.log.getvalue())
        self.assertEqual(self.reply.call_args.kwargs['entities'][0].url, 'https://example.invalid/news')

    def test_details_expandable_quote_and_supported_media(self):
        media = [dict(type=kind, caption=dict(text=kind, credit='출처'), **{kind: {}})
                 for kind in ('video', 'animation', 'audio', 'document', 'voice_note')]
        blocks = [dict(type='details', summary='요약', blocks=[dict(type='expandable_blockquote',
                  blocks=[dict(type='paragraph', text='인용')]), dict(type='divider'), *media])]
        text, _ = rich.extract(dict(blocks=blocks))
        self.assertEqual(text.split('\n\n'), ['요약', '인용', *[m['type']+'\n출처' for m in media]])

    def test_emoji_and_link_inside_table(self):
        blocks = [dict(type='table', cells=[[dict(text=[
            dict(type='custom_emoji', custom_emoji_id='synthetic', alternative_text='😀'),
            dict(type='bold', text=dict(type='url', text='링크', url='https://example.invalid'))])]])]
        text, entities = rich.extract(dict(blocks=blocks))
        types = {e.type: e for e in entities}
        self.assertEqual(types['custom_emoji'].length, 2)
        self.assertEqual(types['text_link'].offset, rich.units(text[:text.index('링크')]))

    async def test_safe_metadata_for_unsupported_and_invalid_span(self):
        for i, (block, expected) in enumerate((
                (dict(type='PRIVATE_TYPE'), 'rich_category=unsupported rich_type=unknown rich_path=blocks[0]'),
                (dict(type='table', cells=[[dict(rowspan=2, text='PRIVATE_CELL')]]),
                 'rich_category=malformed rich_type=table rich_path=blocks[0].cells[0][0]'))):
            (await self.run_flow(self.message([block], message_id=90+i))).assert_not_called()
            self.assertIn(expected, self.log.getvalue())
        self.assertNotIn('PRIVATE_', self.log.getvalue())

    def test_overlap_bad_size_limit_and_caps(self):
        for cells, reason in (
            ([[dict(text='A'), dict(text='B', rowspan=2)],
              [dict(text='C', colspan=2)]], 'overlapping_cell_span'),
            ([[dict(text='A', colspan=21)]], 'invalid_cell_span'),
            ([[dict(text='A', rowspan=True)]], 'invalid_cell_span')):
            with self.subTest(reason=reason), self.assertRaisesRegex(rich.RichFailure, reason):
                rich.extract(dict(blocks=[dict(type='table', cells=cells)]))
        with self.assertRaisesRegex(rich.RichFailure, 'size_limit'):
            rich.extract(dict(blocks=[dict(type='paragraph', text='가'*65537)]))

    def test_only_uncaptioned_media_is_intentional_empty(self):
        with self.assertRaises(rich.RichFailure) as raised:
            rich.extract(dict(blocks=[dict(type='animation', animation={})]))
        self.assertEqual(raised.exception.category, 'empty')

    async def test_injected_cell_marker_never_publishes(self):
        blocks = [dict(type='table', cells=[[dict(text='첫째'), dict(text='둘째')]])]
        response = '[{"id":3,"text":"First __RICH_CELL_START_2__"},{"id":5,"text":"Second"}]'
        await self.run_flow(self.message(blocks), response)
        self.reply.assert_not_awaited()
        self.assertIn('rich_reason=malformed_marker', self.log.getvalue())

    def test_distinct_rich_literal_target_is_not_silently_discarded(self):
        node = dict(type='mention', text='@visible', username='different')
        with self.assertRaisesRegex(rich.RichFailure, 'distinct_literal_label'):
            rich.extract(dict(blocks=[dict(type='paragraph', text=['공지', node])]))

    async def test_bare_url_at_end_of_table_cell_does_not_consume_marker(self):
        url = 'https://example.invalid/notice'
        blocks = [dict(type='table', cells=[[dict(text='공지 '+url), dict(text='안내')]])]
        source, _ = rich.extract(dict(blocks=blocks))
        translated = source.replace(url, '__URL_0__').replace('공지', 'Notice').replace('안내', 'Info')
        mocked = await self.run_table_flow(self.message(blocks), translated)
        self.assertNotIn(url, mocked.call_args.args[0])
        self.assertNotIn('__RICH_CELL', mocked.call_args.args[0])
        self.assertEqual(json.loads(mocked.call_args.args[0])[0]['text'], '공지 __URL_0__')
        self.assertIn('R1C1: Notice '+url, self.reply.call_args.args[0])
