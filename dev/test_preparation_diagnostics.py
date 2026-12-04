"""Synthetic preparation failures only. Never contacts Telegram/Gemini or reads runtime files."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression
from dev import test_bot_commands as command_tests


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.was_disabled = app.LOGGER.disabled
        app.LOGGER.disabled = False
        regression.FlowTests.setUp(self)

    def tearDown(self):
        regression.FlowTests.tearDown(self)
        app.LOGGER.disabled = self.was_disabled

    update = regression.FlowTests.update
    entity = command_tests.CommandTests.entity

    def rows(self):
        return [row for line in self.log.getvalue().splitlines() if line.startswith('{')
                for row in [json.loads(line)] if 'preparation_substage' in row]

    async def fail(self, update):
        with patch.object(app, 'translate') as translate:
            await app.handle(update, self.context)
            translate.assert_not_called()
        self.reply.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0], 'failed')
        self.assertIsNone(app.PREPARATION_CONTEXT.get())
        return self.rows()[-1]

    async def test_custom_emoji_failure_reports_original_unique_types_not_ids(self):
        self.cfg['labels'] = {}
        text = '✅ 비밀 공지'
        update = self.update(text=text, entities=[
            self.entity(text, '비밀', 'bold'), self.entity(text, '공지', 'bold'),
            dict(type='custom_emoji', offset=0, length=1, custom_emoji_id='9000000000000000007')])
        row = await self.fail(update)
        self.assertEqual(row['preparation_substage'], 'custom_emoji.custom_emoji_handling')
        self.assertEqual(row['exception_class'], 'ValueError')
        self.assertEqual(row['entity_types'], ['bold', 'custom_emoji'])
        self.assertEqual((row['entity_count'], row['text_entity_count'], row['caption_entity_count']), (3,3,0))
        self.assertEqual(row['custom_emoji_count'], 1)
        for private in (text, '9000000000000000007', 'Missing private label', 'source_test_bot'):
            self.assertNotIn(private, self.log.getvalue())

    async def test_duplicate_command_reports_range_phase_without_relaxing_validation(self):
        text = '공지 /notice'
        entity = self.entity(text, '/notice')
        row = await self.fail(self.update(text=text, entities=[entity, entity]))
        self.assertEqual(row['preparation_substage'], 'bot_command.entity_range_offset_conversion')
        self.assertEqual(row['placeholder_count'], 1)
        self.assertEqual(row['entity_count'], 2)
        self.assertNotIn('/notice', self.log.getvalue())

    async def test_protected_entity_overlap_is_distinct(self):
        text = '공지 /notice'
        row = await self.fail(self.update(text=text, entities=[self.entity(text,'/notice'),
            self.entity(text,'/notice','url')]))
        self.assertEqual(row['preparation_substage'], 'bot_command.protected_entity_replacement')
        self.assertEqual(row['url_entity_count'], 1)

    async def test_reserved_marker_is_placeholder_generation(self):
        row = await self.fail(self.update(text='공지 __PHONE_NUMBER_0__'))
        self.assertEqual(row['preparation_substage'], 'phone_number.placeholder_generation')
        self.assertEqual(row['entity_count'], 0)
        self.assertNotIn('__PHONE_NUMBER_0__', self.log.getvalue())

    async def test_caption_counts_and_original_entities_survive_replacement(self):
        self.cfg['labels'] = {}
        text = '공지 /notice ✅ #태그'
        entities = [self.entity(text,'/notice'), self.entity(text,'#태그','hashtag'),
                    dict(type='custom_emoji',offset=text.index('✅'),length=1,custom_emoji_id='9000000000000000007')]
        row = await self.fail(self.update(text=None, caption=text, caption_entities=entities,
                         document=dict(file_id='synthetic',file_unique_id='synthetic')))
        self.assertEqual(row['text_entity_count'], 0)
        self.assertEqual(row['caption_entity_count'], 3)
        self.assertEqual(row['entity_types'], ['bot_command','custom_emoji','hashtag'])
        self.assertEqual(row['hashtag_count'], 1)
        self.assertEqual(row['placeholder_count'], 3)
        self.assertNotIn(text, self.log.getvalue())

    async def test_each_outer_operation_and_final_scan_can_be_identified(self):
        cases = [('mask_bot_commands','bot_command.entity_collection'),
                 ('mask_phone_numbers','phone_number.entity_collection'),
                 ('mask_mentions','mention.entity_collection'),
                 ('mask_hashtags','hashtag.entity_collection'),
                 ('mask_spoilers','spoiler.entity_collection'), ('mask_urls','url.entity_collection')]
        for index,(function,stage) in enumerate(cases):
            with self.subTest(function=function), patch.object(app,function,side_effect=ValueError(
                    'PRIVATE_TOKEN https://PRIVATE_URL 010-0000-0000 @PRIVATE_USER')):
                row = await self.fail(self.update(message_id=100+index))
                self.assertEqual(row['preparation_substage'], stage)
                self.assertEqual(row['exception_class'], 'ValueError')
        for private in ('PRIVATE_TOKEN','PRIVATE_URL','010-0000-0000','@PRIVATE_USER','Traceback'):
            self.assertNotIn(private, self.log.getvalue())

    async def test_hashtag_render_and_final_validation_are_distinct(self):
        text = '공지 #태그'
        with patch.object(app, 'korean_hashtag', side_effect=ValueError('PRIVATE')):
            row = await self.fail(self.update(text=text,entities=[self.entity(text,'#태그','hashtag')]))
            self.assertEqual(row['preparation_substage'], 'hashtag.hashtag_preparation')
        with patch.object(app, 'DIAGNOSTIC_MARKERS') as markers:
            markers.findall.side_effect = ValueError('PRIVATE')
            row = await self.fail(self.update(message_id=12))
            self.assertEqual(row['preparation_substage'], 'final_input.final_input_validation')
        self.assertNotIn('PRIVATE', self.log.getvalue())

    async def test_success_and_api_failure_emit_no_preparation_failure(self):
        with patch.object(app,'translate',return_value='Synthetic translation'):
            await app.handle(self.update(),self.context)
        with patch.object(app,'translate',side_effect=app.ApiFailure(400)):
            await app.handle(self.update(message_id=12),self.context)
        self.assertEqual(self.rows(), [])
        self.assertIsNone(app.PREPARATION_CONTEXT.get())

    async def test_metadata_has_exact_allowed_fields(self):
        self.cfg['labels']={}
        row=await self.fail(self.update(text='✅ 공지',entities=[dict(type='custom_emoji',offset=0,length=1,
                             custom_emoji_id='9000000000000000007')]))
        self.assertEqual(set(row), {'source_message_id','stage','preparation_substage','exception_class',
            'entity_types','entity_count','text_entity_count','caption_entity_count','placeholder_count',
            'custom_emoji_count','hashtag_count','url_entity_count','spoiler_count'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
