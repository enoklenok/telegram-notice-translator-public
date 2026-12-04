"""Offline tests for validation recovery and the shared API request budget."""
import unittest
from unittest.mock import AsyncMock, patch

import app
import rich_message
from dev import test_regression as base
from dev.test_rich_message import table_response


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    setUp = base.FlowTests.setUp
    tearDown = base.FlowTests.tearDown
    update = base.FlowTests.update

    def caption(self, tag='#합성태그', kind='video'):
        media = dict(file_id='fixture', file_unique_id='fixture', width=1, height=1)
        payload = [media] if kind == 'photo' else dict(media, duration=1)
        return self.update(text=None, caption=tag,
                           caption_entities=[dict(type='hashtag', offset=0, length=len(tag))],
                           **{kind: payload})

    async def test_invalid_tag_with_intact_boundaries_preserves_original_in_one_request(self):
        output = ' __HASHTAG_START_0__ #합성태그 __HASHTAG_END_0__'
        with patch.object(app, 'translate', return_value=output) as translate:
            await app.handle(self.caption(), self.context)
        translate.assert_called_once()
        self.reply.assert_awaited_once()
        self.assertEqual(self.reply.call_args.args[0].strip(), '#합성태그')
        self.assertNotIn('합성태그', self.log.getvalue())

    async def test_missing_boundary_retries_before_delivery_and_dedupe(self):
        update = self.caption(kind='photo')
        valid = '__HASHTAG_START_0__#SyntheticTag__HASHTAG_END_0__'
        responses = iter(('__HASHTAG_START_0__#Broken', valid))

        def fake_translate(*args, **kwargs):
            self.reply.assert_not_awaited()
            return next(responses)

        with patch.object(app, 'translate', side_effect=fake_translate) as translate:
            await app.handle(update, self.context)
            await app.handle(update, self.context)
        self.assertEqual(translate.call_count, 2)
        self.reply.assert_awaited_once()
        self.assertEqual(self.reply.call_args.args[0], '#SyntheticTag')
        self.assertIn('hashtag_marker_missing', self.log.getvalue())

    async def test_network_retry_uses_the_validation_retry_budget(self):
        with (patch.object(app, 'translate', side_effect=[app.ApiFailure(503), 'Unmarked']) as translate,
              patch.object(app.asyncio, 'sleep', new_callable=AsyncMock)):
            await app.handle(self.caption(), self.context)
        self.assertEqual(translate.call_count, 2)
        self.reply.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'failed')

    async def test_two_invalid_responses_never_send_or_expose_ambiguous_content(self):
        response = '__HASHTAG_START_0__PRIVATE_BODY #Tag__HASHTAG_END_0__'
        with patch.object(app, 'translate', return_value=response) as translate:
            await app.handle(self.caption(), self.context)
        self.assertEqual(translate.call_count, 2)
        self.reply.assert_not_awaited()
        self.assertIn('hashtag_invalid_format', self.log.getvalue())
        self.assertNotIn('PRIVATE_BODY', self.log.getvalue())

    async def test_table_numeric_retry_sends_once(self):
        rich = dict(blocks=[dict(type='table', cells=[
            [dict(text='회의 20:30'), dict(text='금액 1,000')]])])
        coordinates = []
        source, _ = rich_message.extract(rich, coordinates=coordinates)
        good = source.replace('회의', 'Meeting').replace('금액', 'Amount')
        with patch.object(app, 'translate', side_effect=[table_response(good.replace('20:30', '20/30')), table_response(good)]) as translate:
            await app.handle(self.update(text=None, rich_message=rich), self.context)
        self.assertEqual(translate.call_count, 2)
        self.reply.assert_awaited_once()
        self.assertIn('R1C1: Meeting 20:30', self.reply.call_args.args[0])
        self.assertIn('R1C2: Amount 1,000', self.reply.call_args.args[0])
        self.assertNotIn('__RICH_CELL', self.reply.call_args.args[0])


class StructuralTests(unittest.TestCase):
    def validate(self, before, after):
        def envelope(cells):
            return ''.join(f'__RICH_CELL_START_{i}__{cell}__RICH_CELL_END_{i}__'
                           for i, cell in enumerate(['', *cells]))
        rich_message.validate_tables(envelope(before), envelope(after),
                                     ['Table 1', 'R1C1: ', 'R1C2: '], app.DIAGNOSTIC_MARKERS)

    def test_same_display_with_distinct_links_cannot_switch_cells(self):
        first = '__TEXT_LINK_START_0__Info__TEXT_LINK_END_0__'
        second = '__TEXT_LINK_START_1__Info__TEXT_LINK_END_1__'
        self.validate([first, second], [first, second])
        with self.assertRaisesRegex(rich_message.RichFailure, 'table_cell_entity_mismatch'):
            self.validate([first, second], [second, first])

    def test_hashtag_digits_do_not_count_as_numeric_cell_content(self):
        self.validate(['__HASHTAG_START_0__#행사__HASHTAG_END_0__ 42', '__URL_1__'],
                      ['__HASHTAG_START_0__#Event2026__HASHTAG_END_0__ 42', '__URL_1__'])
        with self.assertRaisesRegex(rich_message.RichFailure, 'table_cell_number_mismatch'):
            self.validate(['__URL_42__ 42', ''], ['__URL_42__', ''])
        with self.assertRaisesRegex(rich_message.RichFailure, 'table_cell_empty_mismatch'):
            self.validate(['42', ''], ['', '42'])

    def test_hashtag_marker_failures_have_distinct_reasons(self):
        cases = {
            'hashtag_marker_missing': '__HASHTAG_0__',
            'hashtag_marker_duplicate': '__HASHTAG_0__ __HASHTAG_0__ __HASHTAG_1__',
            'hashtag_marker_unexpected': '__HASHTAG_0__ __HASHTAG_2__',
            'hashtag_marker_order': '__HASHTAG_1__ __HASHTAG_0__',
            'hashtag_extra_outside': '__HASHTAG_0__ __HASHTAG_1__ #Extra',
        }
        for reason, response in cases.items():
            with self.subTest(reason=reason), self.assertRaisesRegex(app.HashtagFailure, reason):
                app.restore_hashtags(response, ['#One', '#Two'])

    def test_scoped_korean_tag_stays_literal(self):
        from telegram import MessageEntity
        tag = '#공지@example'
        masked, _, hashtags = app.mask_hashtags(tag, (MessageEntity('hashtag', 0, len(tag)),))
        self.assertEqual(masked, '__HASHTAG_0__')
        self.assertEqual(app.restore_hashtags(masked, hashtags), tag)
