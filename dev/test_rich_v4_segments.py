"""Offline checks for the table JSON protocol and deterministic assembly."""
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import app
import rich_message as rich
from dev import test_regression as base
from telegram import MessageEntity


class SegmentFlowTests(unittest.IsolatedAsyncioTestCase):
    setUp = base.FlowTests.setUp
    tearDown = base.FlowTests.tearDown
    update = base.FlowTests.update

    def notice(self, cells, **fields):
        return self.update(text=None, rich_message=dict(blocks=[
            dict(type='paragraph', text='공지'),
            dict(type='table', cells=cells),
        ]), **fields)

    def test_structured_request_contract(self):
        def fake_urlopen(request, timeout):
            body = json.loads(request.data)
            self.assertEqual(body['generationConfig']['responseMimeType'], 'application/json')
            self.assertEqual(body['generationConfig']['responseJsonSchema'], rich.SEGMENT_SCHEMA)
            self.assertIn(app.MODEL, request.full_url)
            return io.StringIO(json.dumps({'candidates': [{'finishReason': 'STOP', 'content': {
                'parts': [{'text': '[{"id":0,"text":"Notice"}]'}]}}]}))
        with patch.object(app, 'urlopen', side_effect=fake_urlopen) as http:
            result = app.translate('[]', 'synthetic', response_schema=rich.SEGMENT_SCHEMA)
        http.assert_called_once()
        self.assertEqual(json.loads(result), [{'id': 0, 'text': 'Notice'}])

    async def test_five_tables_92_protected_markers_one_request(self):
        blocks = [dict(type='heading', size=1, text='공지')]
        urls = []
        for table in range(5):
            rows = [[dict(text='제목', rowspan=2, colspan=2),
                     dict(text='2031-07-16 09:20')], [dict(text='')]]
            for item in range(10 if table == 0 else 9):
                url = f'https://example.invalid/{table}/{item}'
                urls.append(url)
                rows.append([dict(text=['😀 기사 ', dict(type='url', text='같은 문구', url=url)]),
                             dict(text='설명' + '가' * 90), {}])
            blocks.append(dict(type='table', cells=rows))
            blocks.append(dict(type='paragraph', text=f'다음 {table}'))
        update = self.update(text=None, rich_message=dict(blocks=blocks))

        def reply_json(payload, key, **kwargs):
            self.assertTrue(kwargs['json_mode'])
            self.assertEqual(kwargs['response_schema'], rich.SEGMENT_SCHEMA)
            self.assertNotIn('__RICH_CELL', payload)
            self.assertNotIn('example.invalid', payload)
            self.assertGreaterEqual(len(app.TEXT_LINK_MARKER.findall(payload)), 92)
            rows = json.loads(payload)
            self.assertTrue(all(row['text'].strip() for row in rows))
            for row in rows:
                row['text'] = (row['text'].replace('공지', 'Notice').replace('제목', 'Title')
                               .replace('기사', 'Article').replace('같은 문구', 'Read')
                               .replace('설명', 'Description ').replace('가', 'a')
                               .replace('다음', 'Next'))
            return json.dumps(rows[::-1], ensure_ascii=False)

        with patch.object(app, 'translate', side_effect=reply_json) as translate:
            await app.handle(update, self.context)
        translate.assert_called_once()
        self.assertGreater(self.reply.await_count, 1)
        output = ''.join(call.args[0] for call in self.reply.call_args_list)
        self.assertEqual(output.count('2031-07-16 09:20'), 5)
        self.assertIn('R1C1–R2C2: Title', output)
        self.assertIn('R2C3: ', output)
        self.assertNotIn('__RICH_CELL', output)
        self.assertLess(output.index('Table 1'), output.index('Next 0'))
        self.assertLess(output.index('Next 0'), output.index('Table 2'))
        delivered = []
        for call in self.reply.call_args_list:
            text = call.args[0].encode('utf-16-le')
            for entity in call.kwargs.get('entities') or ():
                self.assertEqual(text[entity.offset*2:(entity.offset+entity.length)*2].decode('utf-16-le'), 'Read')
                delivered.append(entity.url)
        self.assertEqual(delivered, urls)

    async def test_both_attempts_invalid_never_enqueue_or_send(self):
        cfg = dict(self.cfg, user_reply_outbox=SimpleNamespace(enqueue=Mock(), tick=AsyncMock()))
        update = self.notice([[dict(text='합성')]])
        with patch.object(app, 'translate', return_value='[{"id":0,"text":"Notice"}') as translate:
            await app.process_message(update.message, cfg)
        self.assertEqual(translate.call_count, 2)
        cfg['user_reply_outbox'].enqueue.assert_not_called()
        self.reply.assert_not_awaited()
        self.assertIn('segment_invalid_json', self.log.getvalue())
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'failed')

    async def test_truncated_response_retries_within_budget(self):
        update = self.notice([[dict(text='합성')]])
        with patch.object(app, 'translate', side_effect=[
                app.IncompleteTranslation('Gemini did not return a complete translation'),
                '[{"id":0,"text":"Notice"},{"id":3,"text":"Example"}]']) as translate:
            await app.handle(update, self.context)
        self.assertEqual(translate.call_count, 2)
        self.reply.assert_awaited_once()
        self.assertIn('segment_response_incomplete', self.log.getvalue())

    async def test_transport_retry_consumes_budget_even_if_segments_missing(self):
        update = self.notice([[dict(text='합성')]])
        with (patch.object(app, 'translate', side_effect=[app.ApiFailure(503), '[]']) as translate,
              patch.object(app.asyncio, 'sleep', new_callable=AsyncMock)):
            await app.handle(update, self.context)
        self.assertEqual(translate.call_count, 2)
        self.reply.assert_not_awaited()
        self.assertIn('segment_id_missing', self.log.getvalue())

    async def test_spoiler_and_hashtag_fallback_survive_reassembly(self):
        label = dict(type='hashtag', text='#합성', hashtag='합성')
        update = self.notice([[dict(text=['😀 ', dict(type='spoiler', text='내용'), ' ', label])]])

        def translate(payload, key, **kwargs):
            rows = json.loads(payload)
            for row in rows:
                row['text'] = row['text'].replace('공지', 'Notice').replace('내용', 'Hidden')
            return json.dumps(rows)

        with patch.object(app, 'translate', side_effect=translate) as mock:
            await app.handle(update, self.context)
        mock.assert_called_once()
        self.reply.assert_awaited_once()
        sent = self.reply.call_args.args[0]
        entity, = self.reply.call_args.kwargs['entities']
        self.assertEqual((entity.type, entity.offset, entity.length),
                         ('spoiler', rich.units(sent[:sent.index('Hidden')]), len('Hidden')))
        self.assertIn('#합성', sent)

    async def test_custom_emoji_translation_and_existing_spoiler_exclusion(self):
        emoji = dict(type='custom_emoji', custom_emoji_id=next(iter(app.CUSTOM_EMOJI_KEYS)),
                     alternative_text='😀')
        key = app.CUSTOM_EMOJI_KEYS[emoji['custom_emoji_id']]
        self.cfg['labels'][key] = 'mark'
        for index, extras in enumerate(([], [dict(type='spoiler', text='비밀')])):
            update = self.notice([[dict(text=[emoji, ' 표', *extras])]], message_id=70+index)
            with patch.object(app, 'translate', return_value=
                              '[{"id":0,"text":"Notice"},{"id":3,"text":"mark Table"}]') as mock:
                await app.handle(update, self.context)
            self.assertEqual(mock.call_count, int(not extras))
            if not extras:
                self.assertIn('mark', json.loads(mock.call_args.args[0])[1]['text'])
                self.assertIn('mark Table', self.reply.call_args.args[0])
        self.reply.assert_awaited_once()


class SegmentValidationTests(unittest.TestCase):
    def test_bad_segment_ids_and_types(self):
        table = rich.TableSegments('__RICH_CELL_START_0__본문__RICH_CELL_END_0__',
                                   ['R1C1'], app.DIAGNOSTIC_MARKERS)
        for response, reason in (
            ('[]', 'segment_id_missing'),
            ('[{"id":1,"text":"One"},{"id":1,"text":"Two"}]', 'segment_id_duplicate'),
            ('[{"id":4,"text":"One"}]', 'segment_id_unexpected'),
            ('[{"id":true,"text":"One"}]', 'segment_invalid_structure'),
            ('[{"id":1,"text":""}]', 'segment_invalid_text'),
            ('[{"id":1,"id":1,"text":"One"}]', 'segment_field_duplicate'),
            ('[{"id":1,"text":"__RICH_CELL_START_0__"}]', 'malformed_marker'),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(rich.RichFailure, reason):
                table.reassemble(response)

    def test_entity_cannot_cross_table_marker(self):
        source = '😀__RICH_CELL_START_0__표__RICH_CELL_END_0__'
        rich.check_table_entity_boundaries(source, [MessageEntity('bold', 0, 2)])
        with self.assertRaisesRegex(rich.RichFailure, 'table_entity_boundary'):
            rich.check_table_entity_boundaries(source, [MessageEntity('bold', 0, 3)])

    def test_url_keeps_its_own_cell_even_when_order_is_unchanged(self):
        source = ('__RICH_CELL_START_0__표 __URL_0____RICH_CELL_END_0__'
                  '__RICH_CELL_START_1__기사__RICH_CELL_END_1__')
        coordinates = ['R1C1', 'R1C2']
        parts = rich.TableSegments(source, coordinates, app.DIAGNOSTIC_MARKERS)
        changed = parts.reassemble('[{"id":1,"text":"Table"},{"id":3,"text":"Article __URL_0__"}]')
        with self.assertRaisesRegex(rich.RichFailure, 'table_cell_entity_mismatch'):
            rich.validate_tables(source, changed, coordinates, app.DIAGNOSTIC_MARKERS)

    def test_internal_marker_diagnostics(self):
        start, end = '__RICH_CELL_START_0__', '__RICH_CELL_END_0__'
        for source, reason in (
            (start, 'marker_missing'),
            (start + start + end, 'marker_duplicate'),
            (end + start, 'marker_order_mismatch'),
            (start + end + '__RICH_CELL_BROKEN', 'malformed_marker'),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(rich.RichFailure, reason):
                rich.TableSegments(source, ['R1C1'], app.DIAGNOSTIC_MARKERS)
