"""Synthetic metadata-only diagnostics; no Telegram/Gemini network calls."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from dev import diagnose_pipeline as diag
from dev import test_regression as regression


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    setUp = regression.FlowTests.setUp
    tearDown = regression.FlowTests.tearDown
    update = regression.FlowTests.update

    def test_source_filter_parity(self):
        cases = [({}, None), ({'from': None}, 'from_user_missing'),
                 ({'sender_chat': {'id': -42, 'type': 'channel', 'title': 'PRIVATE'}}, 'sender_chat_present'),
                 ({'chat': {'id': -99, 'type': 'supergroup'}}, 'chat_id_mismatch'),
                 ({'chat': {'id': 99, 'type': 'private'}}, 'chat_type_not_group'),
                 ({'message_thread_id': 99}, 'thread_id_mismatch'),
                 ({'from': {'id': 3, 'is_bot': False, 'first_name': 'PRIVATE', 'username': 'source_test_bot'}}, 'from_user_not_bot'),
                 ({'from': {'id': 3, 'is_bot': True, 'first_name': 'PRIVATE'}}, 'from_user_id_mismatch'),
                 ({'from': {'id': 3, 'is_bot': True, 'first_name': 'PRIVATE', 'username': 'other_bot'}}, 'from_user_id_mismatch')]
        for changes, reason in cases:
            self.assertEqual(diag.source_reject_reason(self.update(**changes).message, self.cfg), reason)

    async def test_mirror_matches_actual_production_gate(self):
        for changes in ({}, {'sender_chat': {'id': -42, 'type': 'channel', 'title': 'PRIVATE'}},
                        {'message_thread_id': 99}, {'from': None},
                        {'from': {'id': 3, 'is_bot': False, 'first_name': 'PRIVATE'}},
                        {'from': {'id': 3, 'is_bot': True, 'first_name': 'PRIVATE'}}):
            with patch.object(app, 'process_message', new_callable=AsyncMock) as process:
                update = self.update(**changes)
                await app.handle(update, self.context)
                self.assertEqual(process.await_count == 1,
                                 diag.source_reject_reason(update.message, self.cfg) is None)

    def test_forward_origin_is_metadata_not_authorization(self):
        for origin in (None, {'type': 'hidden_user', 'date': 1, 'sender_user_name': 'PRIVATE'},
                       {'type': 'user', 'date': 1, 'sender_user': {'id': 88, 'is_bot': False, 'first_name': 'PRIVATE'}}):
            rows = diag.inspect_update(self.update(forward_origin=origin), self.cfg)
            self.assertTrue(all(row['decision'] == 'accepted' for row in rows))
            self.assertNotIn('PRIVATE', json.dumps(rows))

    def test_long_caption_is_accepted_without_body_logging(self):
        message = self.update(text=None, caption='비밀공지 ' * 200,
                              photo=[{'file_id': 'PRIVATE', 'file_unique_id': 'PRIVATE', 'width': 1, 'height': 1}],
                              media_group_id='PRIVATE').message
        rows = diag.inspect_update(type('U', (), {'message': message})(), self.cfg)
        self.assertTrue(all(row['decision'] == 'accepted' for row in rows))
        self.assertTrue(rows[0]['has_caption']); self.assertFalse(rows[0]['has_text'])
        self.assertTrue(rows[0]['media_group_id_present'])
        self.assertNotIn('비밀', json.dumps(rows, ensure_ascii=False)); self.assertNotIn('PRIVATE', json.dumps(rows))

    def test_content_rejection_explained(self):
        update = self.update(entities=[{'type': 'code', 'offset': 0, 'length': 2, 'url': 'https://PRIVATE'}])
        rows = diag.inspect_update(update, self.cfg)
        self.assertEqual(rows[0]['decision'], 'accepted')
        self.assertEqual(rows[1]['reject_reason'], 'unsupported_entity:code')
        self.assertNotIn('PRIVATE', json.dumps(rows))

    def test_missing_album_caption_is_explained(self):
        update = self.update(text=None, media_group_id='PRIVATE', photo=[{
            'file_id': 'PRIVATE', 'file_unique_id': 'PRIVATE', 'width': 1, 'height': 1}])
        self.assertEqual(diag.inspect_update(update, self.cfg)[1]['reject_reason'], 'caption_missing')

    def test_non_message_update_explained(self):
        self.assertEqual(diag.inspect_update(type('U', (), {'message': None})(), self.cfg)[0]['reject_reason'], 'not_message_update')

    async def test_live_wrappers_keep_pipeline_and_report_stages(self):
        # Restore every module function even after test failure; no wrappers enter production.
        uninstall = diag.install_worker_diagnostics()
        try:
            with patch.object(app, 'translate', return_value='Synthetic English'):
                await app.handle(self.update(), self.context)
            self.reply.assert_awaited_once()
            rows = [json.loads(line) for line in self.log.getvalue().splitlines() if line.startswith('{')]
            self.assertEqual([row['stage'] for row in rows], [
                'gemini_request_started', 'telegram_send_started', 'success'])
            self.assertNotIn('Synthetic English', self.log.getvalue())
        finally:
            uninstall()

    async def test_gemini_failure_reports_stage_without_exception_or_send(self):
        uninstall = diag.install_worker_diagnostics()
        try:
            with patch.object(app, 'translate', side_effect=RuntimeError('PRIVATE https://secret')):
                await app.handle(self.update(), self.context)
            self.reply.assert_not_awaited()
            self.assertIn('gemini_request_failed', self.log.getvalue())
            self.assertNotIn('PRIVATE', self.log.getvalue()); self.assertNotIn('https://secret', self.log.getvalue())
        finally:
            uninstall()

    async def test_send_failure_reports_stage_without_exception_contents(self):
        from telegram.error import BadRequest
        uninstall = diag.install_worker_diagnostics()
        try:
            self.reply.side_effect = BadRequest('PRIVATE')
            with patch.object(app, 'translate', return_value='Synthetic English'):
                await app.handle(self.update(), self.context)
            self.assertIn('telegram_send_failed', self.log.getvalue())
            self.assertNotIn('PRIVATE', self.log.getvalue())
        finally:
            uninstall()

    async def test_restore_failure_reports_exact_gate_without_body(self):
        uninstall = diag.install_worker_diagnostics()
        try:
            update = self.update(text='공지 https://example.invalid', entities=[
                {'type': 'url', 'offset': 3, 'length': len('https://example.invalid')}])
            with patch.object(app, 'translate', return_value='Missing placeholder'):
                await app.handle(update, self.context)
            self.assertIn('restore_urls', self.log.getvalue())
            self.assertIn('placeholder_missing', self.log.getvalue())
            self.assertNotIn('example.invalid', self.log.getvalue())
            self.reply.assert_not_awaited()
        finally:
            uninstall()

    def test_synthetic_reproductions_use_exact_seven_fields_and_keep_strict_validation(self):
        fields = {'message_id','stage','error_reason','input_length','output_length',
                  'placeholder_count','missing_placeholder_count'}
        for mode, stage, reason, missing in (
                ('intact','reproduction_completed',None,0),
                ('missing_url','restore_urls','placeholder_missing',1),
                ('missing_phone','restore_phone_numbers','placeholder_missing',1),
                ('duplicate_url','restore_urls','placeholder_duplicate',0),
                ('duplicate_phone','restore_phone_numbers','placeholder_duplicate',0)):
            self.log.seek(0); self.log.truncate()
            self.assertEqual(diag.reproduce(mode), mode == 'intact')
            rows = [json.loads(line) for line in self.log.getvalue().splitlines()]
            self.assertTrue(all(set(row) == fields for row in rows))
            self.assertEqual(rows[-1]['stage'],stage)
            self.assertEqual(rows[-1]['error_reason'],reason)
            self.assertEqual(rows[-1]['missing_placeholder_count'],missing)
            self.assertEqual(rows[-1]['placeholder_count'],2)
            for secret in ('010-0000-0000','https://example.invalid/notice/','신청','PRIVATE'):
                self.assertNotIn(secret,self.log.getvalue())

    async def test_real_translate_validation_emits_empty_and_incomplete_codes(self):
        import io
        for data, reason in (
            ({'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':''}]}}]},'gemini_empty_response'),
            ({'candidates':[{'finishReason':'MAX_TOKENS','content':{'parts':[{'text':'PRIVATE'}]}}]},'gemini_incomplete_response'),
            ({'candidates':[]},'gemini_incomplete_response')):
            self.log.seek(0); self.log.truncate()
            uninstall = diag.install_worker_diagnostics()
            try:
                with patch.object(app,'urlopen',return_value=io.StringIO(json.dumps(data))):
                    await app.handle(self.update(),self.context)
                self.assertIn(reason,self.log.getvalue())
                self.reply.assert_not_awaited()
                self.assertNotIn('PRIVATE',self.log.getvalue())
            finally:
                uninstall()
                self.store.db.execute('delete from messages'); self.store.db.commit()

    def test_reordered_markers_remain_rejected_without_being_misclassified_missing(self):
        uninstall = diag.install_worker_diagnostics()
        try:
            with self.assertRaises(RuntimeError):
                app.restore_urls('__URL_1__ __URL_0__',['PRIVATE1','PRIVATE2'])
            row=json.loads(self.log.getvalue().splitlines()[-1])
            self.assertEqual(row['error_reason'],'placeholder_restore_failed')
            self.assertEqual(row['missing_placeholder_count'],0)
            self.assertNotIn('PRIVATE',self.log.getvalue())
        finally:
            uninstall()


if __name__ == '__main__':
    unittest.main()
