"""Startup tests use only synthetic env/labels and temporary directories; no API calls."""
import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.labels = Path(self.tmp.name) / 'synthetic-labels.json'
        self.labels.write_text(json.dumps(dict(header_1='SYNTHETIC', mark_1='A', mark_2='B')))
        self.env = dict(TELEGRAM_BOT_TOKEN='PRIVATE_TOKEN', GEMINI_API_KEY='PRIVATE_KEY',
            TARGET_CHAT_ID='-100123', TARGET_THREAD_ID='7', TARGET_BOT_ID='123',
            PRIVATE_LABELS_FILE=str(self.labels))
        self.output=io.StringIO()
        self.handler=logging.StreamHandler(self.output)
        self.was_disabled=app.LOGGER.disabled
        self.old_level=app.LOGGER.level
        app.LOGGER.disabled=False
        app.LOGGER.setLevel(logging.INFO)
        app.LOGGER.addHandler(self.handler)

    def tearDown(self):
        app.LOGGER.removeHandler(self.handler)
        app.LOGGER.disabled=self.was_disabled
        app.LOGGER.setLevel(self.old_level)
        self.tmp.cleanup()

    def launch(self, failure=None):
        builder=MagicMock()
        builder.token.return_value=builder
        builder.concurrent_updates.return_value=builder
        builder.post_shutdown.return_value=builder
        application=builder.build.return_value
        application.bot_data={}
        actual_data_check=app.preflight_data_directory
        with patch.dict(os.environ,self.env,clear=True), patch.object(app,'configure_logging'), patch.object(
                app.Application,'builder',return_value=builder) as create, patch.object(app,'Store') as store, patch.object(
                app,'open_forward_store'), patch.object(app,'preflight_data_directory',
                    side_effect=lambda: actual_data_check(Path(self.tmp.name)/'data')):
            if failure:
                with self.assertRaises(SystemExit) as caught:
                    app.main()
                self.assertNotEqual(caught.exception.code,0)
                create.assert_not_called()
                store.assert_not_called()
                self.assertIn('status=startup_failed reason='+failure,self.output.getvalue())
            else:
                app.main()
                application.run_polling.assert_called_once()
                self.assertIn('status=started',self.output.getvalue())
        for private in ('PRIVATE_TOKEN','PRIVATE_KEY','SYNTHETIC', str(self.labels), 'Traceback'):
            self.assertNotIn(private,self.output.getvalue())

    def test_private_labels_env_required(self):
        del self.env['PRIVATE_LABELS_FILE']
        self.launch('private_labels_file_missing')

    def test_private_labels_file_missing(self):
        self.labels.unlink()
        self.launch('private_labels_file_missing')

    def test_private_labels_unreadable(self):
        with patch.object(app.os,'access',return_value=False), patch.object(app,'load_labels') as read:
            self.launch('private_labels_file_unreadable')
            read.assert_not_called()

    def test_os_read_denial_prevents_polling(self):
        with patch.object(app, 'load_labels', side_effect=PermissionError('PRIVATE_PATH')):
            self.launch('private_labels_file_unreadable')

    def test_data_write_denial_prevents_polling(self):
        with patch.object(app.tempfile, 'TemporaryFile', side_effect=PermissionError('PRIVATE_PATH')):
            self.launch('data_directory_not_writable')

    def test_private_labels_invalid_json(self):
        self.labels.write_text('{SYNTHETIC invalid')
        self.launch('private_labels_invalid_json')

    def test_invalid_label_shapes_and_missing_required_keys(self):
        for labels in ({}, {'header_1':'A'}, {'header_1':'A','mark_1':'B','mark_2':''}, ['A'],
                       {'header_1':'A','mark_1':'B','mark_2':3}):
            self.labels.write_text(json.dumps(labels))
            self.launch('private_labels_invalid_config')

    def test_valid_config_disabled_forward_needs_no_test_variables(self):
        self.env['ENABLE_FORWARD_TEST']='0'
        self.launch()

    def test_forward_enabled_requires_complete_ids(self):
        self.env['ENABLE_FORWARD_TEST']='1'
        self.launch('forward_test_config_missing')

    def test_valid_forward_settings(self):
        self.env.update(ENABLE_FORWARD_TEST='1', TEST_CHAT_ID='-100456', TEST_THREAD_ID='8', TEST_USER_ID='456')
        self.launch()

    def test_invalid_target_bot_id(self):
        for value in ('', '0', '-1', 'PRIVATE_VALUE', '1.5'):
            self.env['TARGET_BOT_ID']=value
            self.launch('invalid_target_bot_id')

    def test_required_credentials_and_integer_settings(self):
        for field,reason in [('TELEGRAM_BOT_TOKEN','telegram_bot_token_missing'),
                             ('GEMINI_API_KEY','gemini_api_key_missing'),
                             ('TARGET_CHAT_ID','invalid_target_chat_id'),
                             ('TARGET_THREAD_ID','invalid_target_thread_id')]:
            value=self.env.pop(field)
            self.launch(reason)
            self.env[field]=value

    def test_data_directory_creatable_and_not_writable(self):
        path=Path(self.tmp.name)/'new-data'
        app.preflight_data_directory(path)
        self.assertTrue(path.is_dir())
        with patch.object(app.os,'access',return_value=False):
            with self.assertRaises(app.PreflightFailure) as caught:
                app.preflight_data_directory(path)
            self.assertEqual(caught.exception.reason,'data_directory_not_writable')
        with patch.object(app.tempfile,'TemporaryFile',side_effect=PermissionError('PRIVATE')):
            with self.assertRaises(app.PreflightFailure):
                app.preflight_data_directory(path)

    def test_preflight_script_shell_syntax(self):
        script=Path(__file__).resolve().parents[1]/'deploy'/'preflight.sh'
        result=subprocess.run(['bash','-n',str(script)],capture_output=True)
        self.assertEqual(result.returncode,0)


class PromptTests(unittest.TestCase):
    def test_no_calendar_conversion_or_parenthetical_inference(self):
        for instruction in ('Do not infer or add information', 'Do not convert calendar systems or years',
                            'Do not add parenthetical explanations or inferred equivalents',
                            'Do not expand organization-specific terms',
                            'translate conservatively rather than guessing',
                            'Preserve numbers, dates, names, and factual qualifiers exactly',
                            'never append an inferred year such as (2023)'):
            self.assertIn(instruction,app.PROMPT)

    def test_real_request_contains_rules_and_preserves_input_without_network(self):
        source='프로젝트 43년 7월 15일 수요일'
        response=io.StringIO(json.dumps({'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':
            'Wednesday, July 15, Project Year 43'}]}}]}))
        with patch.object(app,'urlopen',return_value=response) as request:
            result=app.translate(source,'synthetic-key')
        body=json.loads(request.call_args.args[0].data)
        self.assertEqual(body['contents'][0]['parts'][0]['text'],source)
        self.assertIn('Do not convert calendar systems or years',body['systemInstruction']['parts'][0]['text'])
        self.assertNotIn('2023',result)
        self.assertIn('43',result)
        self.assertIn('July 15',result)


if __name__=='__main__':
    unittest.main(verbosity=2)
