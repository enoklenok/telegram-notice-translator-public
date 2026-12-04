"""Production-path reason logging: mocked providers, no credentials or network."""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as regression
from telegram.error import BadRequest, TimedOut


class PipelineFailureLoggingTests(unittest.IsolatedAsyncioTestCase):
    setUp = regression.FlowTests.setUp
    tearDown = regression.FlowTests.tearDown
    update = regression.FlowTests.update
    fields = {'message_id', 'stage', 'error_reason', 'input_length', 'output_length',
              'placeholder_count', 'missing_placeholder_count'}

    def failure(self):
        rows = [json.loads(line) for line in self.log.getvalue().splitlines() if line.startswith('{')]
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]), self.fields)
        for private in ('PRIVATE', 'https://example.invalid', '010-0000-0000', self.cfg['api_key']):
            self.assertNotIn(private, self.log.getvalue())
        return rows[0]

    def notice(self):
        text = '공지 https://example.invalid 문의 010-0000-0000, 7월16일 9시~10시20분 12명'
        phone = '010-0000-0000'
        return self.update(text=text, entities=[{'type': 'phone_number', 'offset': text.index(phone), 'length': len(phone)}])

    async def response(self, translated):
        with patch.object(app, 'translate', return_value=translated):
            await app.handle(self.notice(), self.context)

    async def test_missing_url(self):
        await self.response('PRIVATE __PHONE_NUMBER_0__')
        row = self.failure()
        self.assertEqual((row['stage'], row['error_reason']), ('restore_urls', 'placeholder_missing'))
        self.assertEqual(row['placeholder_count'], 2)
        self.assertEqual(row['missing_placeholder_count'], 1)
        self.assertEqual(row['input_length'], len(self.notice().message.text))
        self.assertEqual(row['output_length'], len('PRIVATE __PHONE_NUMBER_0__'))
        self.reply.assert_not_awaited()

    async def test_duplicate_url(self):
        await self.response('PRIVATE __URL_0__ __URL_0__ __PHONE_NUMBER_0__')
        row = self.failure()
        self.assertEqual((row['stage'], row['error_reason']), ('restore_urls', 'placeholder_duplicate'))
        self.assertEqual(row['missing_placeholder_count'], 0)
        self.reply.assert_not_awaited()

    async def test_missing_phone(self):
        await self.response('PRIVATE __URL_0__')
        row = self.failure()
        self.assertEqual((row['stage'], row['error_reason']), ('restore_phone_numbers', 'placeholder_missing'))
        self.assertEqual(row['missing_placeholder_count'], 1)
        self.reply.assert_not_awaited()

    async def test_duplicate_phone(self):
        await self.response('PRIVATE __URL_0__ __PHONE_NUMBER_0__ __PHONE_NUMBER_0__')
        row = self.failure()
        self.assertEqual((row['stage'], row['error_reason']), ('restore_phone_numbers', 'placeholder_duplicate'))
        self.assertEqual(row['missing_placeholder_count'], 0)
        self.reply.assert_not_awaited()

    async def test_missing_count_covers_whole_response(self):
        await self.response('PRIVATE')
        row = self.failure()
        self.assertEqual(row['stage'], 'restore_urls')
        self.assertEqual(row['missing_placeholder_count'], 2)

    async def test_reordering_is_still_rejected(self):
        with patch.object(app, 'translate', return_value='PRIVATE __URL_1__ __URL_0__'):
            await app.handle(self.update(text='공지 https://example.invalid/a https://example.invalid/b'), self.context)
        row = self.failure()
        self.assertEqual((row['stage'], row['error_reason']), ('restore_urls', 'placeholder_restore_failed'))
        self.assertEqual(row['missing_placeholder_count'], 0)
        self.reply.assert_not_awaited()

    async def test_unknown_extra_marker_is_still_rejected(self):
        with patch.object(app, 'translate', return_value='PRIVATE __URL_99__'):
            await app.handle(self.update(), self.context)
        row = self.failure()
        self.assertEqual((row['stage'], row['error_reason']), ('restore_urls', 'placeholder_restore_failed'))
        self.reply.assert_not_awaited()

    async def test_empty_response_from_real_translate_validator(self):
        data = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': ''}]}}]}
        with patch.object(app, 'urlopen', return_value=io.StringIO(json.dumps(data))):
            await app.handle(self.notice(), self.context)
        row = self.failure()
        self.assertEqual(row['error_reason'], 'gemini_empty_response')
        self.assertEqual(row['output_length'], 0)
        self.assertIsNone(row['missing_placeholder_count'])
        self.reply.assert_not_awaited()

    async def test_incomplete_response_from_real_translate_validator(self):
        data = {'candidates': [{'finishReason': 'MAX_TOKENS', 'content': {'parts': [{'text': 'PRIVATE'}]}}]}
        with patch.object(app, 'urlopen', return_value=io.StringIO(json.dumps(data))):
            await app.handle(self.notice(), self.context)
        row = self.failure()
        self.assertEqual(row['error_reason'], 'gemini_incomplete_response')
        self.assertIsNone(row['output_length'])
        self.assertIsNone(row['missing_placeholder_count'])
        self.reply.assert_not_awaited()

    async def test_request_failure_hides_exception(self):
        with patch.object(app, 'translate', side_effect=app.ApiFailure(400)):
            await app.handle(self.notice(), self.context)
        row = self.failure()
        self.assertEqual((row['stage'], row['error_reason']), ('gemini_request', 'gemini_request_failed'))
        self.reply.assert_not_awaited()

    async def test_send_rejection_keeps_failed_status(self):
        self.reply.side_effect = BadRequest('PRIVATE https://secret')
        with patch.object(app, 'translate', return_value='PRIVATE'):
            await app.handle(self.update(), self.context)
        row = self.failure()
        self.assertEqual((row['stage'], row['error_reason']), ('telegram_send', 'telegram_send_failed'))
        self.assertEqual(self.store.db.execute('select status from messages').fetchone()[0], 'failed')
        self.reply.assert_awaited_once()

    async def test_send_timeout_keeps_uncertain_and_never_replays(self):
        self.reply.side_effect = TimedOut('PRIVATE')
        with patch.object(app, 'translate', return_value='PRIVATE') as translate:
            await app.handle(self.update(), self.context)
            await app.handle(self.update(), self.context)
        self.assertEqual(self.failure()['error_reason'], 'telegram_send_failed')
        self.assertEqual(self.store.db.execute('select status from messages').fetchone()[0], 'uncertain')
        self.reply.assert_awaited_once(); translate.assert_called_once()

    async def test_success_has_no_new_diagnostic_log(self):
        translated = 'PRIVATE __URL_0__ __PHONE_NUMBER_0__'
        with patch.object(app, 'translate', return_value=translated):
            await app.handle(self.notice(), self.context)
        self.reply.assert_awaited_once()
        self.assertEqual(self.store.db.execute('select status from messages').fetchone()[0], 'sent')
        self.assertFalse(any(line.startswith('{') for line in self.log.getvalue().splitlines()))
        self.assertNotIn('PRIVATE', self.log.getvalue())


if __name__ == '__main__':
    unittest.main()
