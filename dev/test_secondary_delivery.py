"""User-only translation route, legacy fan-out quarantine and durable reply tests."""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from secondary_outbox import Outbox
from cryptography.fernet import Fernet
from dev import test_regression as base
from telegram.error import TimedOut

class UserRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old_disabled=app.LOGGER.disabled;app.LOGGER.disabled=False
        base.FlowTests.setUp(self)
        self.user_store=app.Store(Path(self.tmp.name)/'user.sqlite3')
        self.key=Fernet.generate_key()
        self.engine=Outbox(self.user_store.db,self.key,app.LOGGER,reply_mode=True,
                          allowed_chat=-1009000000002,allowed_thread=7122)
        self.user_cfg=dict(chat_id=-1009000000002,thread_id=7122,sender_id=900000001,
            store=self.user_store,rate_limit=app.RateLimit(),api_key='synthetic',labels={},user_reply_outbox=self.engine)
        self.cfg['user_translation']=self.user_cfg
        self.bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=999)))
        self.context.bot=self.bot
        self.context.application.bot=self.bot
    def tearDown(self):
        self.user_store.close();base.FlowTests.tearDown(self);app.LOGGER.disabled=self.old_disabled
    update=base.FlowTests.update
    def user(self,**changes):
        return self.update(**{**dict(chat=dict(id=-1009000000002,type='supergroup'),message_thread_id=7122,
            **{'from':dict(id=900000001,is_bot=False,first_name='Synthetic')}),**changes})
    async def run_route(self,update):
        with patch.object(app,'translate',return_value='Synthetic translation') as translate:
            await app.route_update(update,self.context)
        return translate
    async def test_primary_has_no_fanout_even_with_legacy_config(self):
        self.cfg['secondary_delivery']=dict(chat_id=-1009000000002,thread_id=7122)
        await self.run_route(self.update())
        self.reply.assert_awaited_once();self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.user_store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0],0)
    async def test_direct_and_forwarded_user_messages_reply_in_topic(self):
        for i,origin in enumerate((None,dict(type='hidden_user',date=0,sender_user_name='PRIVATE'))):
            translate=await self.run_route(self.user(message_id=20+i,forward_origin=origin))
            translate.assert_called_once()
            kwargs=self.bot.send_message.call_args.kwargs
            self.assertEqual(kwargs['chat_id'],-1009000000002);self.assertEqual(kwargs['message_thread_id'],7122)
            self.assertEqual(kwargs['reply_parameters'].message_id,20+i)
            self.assertFalse(kwargs['reply_parameters'].allow_sending_without_reply)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0],0)
        self.assertEqual(len(self.cfg['rate_limit'].recent),0)
        self.assertEqual(len(self.user_cfg['rate_limit'].recent),2)
    async def test_wrong_sender_forward_origin_topic_bot_and_sender_chat_rejected(self):
        for changes in ({'from':dict(id=999,is_bot=False,first_name='Synthetic')},
            {'from':dict(id=900000001,is_bot=True,first_name='Synthetic')},
            dict(message_thread_id=7121),dict(sender_chat=dict(id=-1009000000002,type='supergroup'))):
            translate=await self.run_route(self.user(forward_origin=dict(type='user',date=0,sender_user=dict(
                id=900000001,is_bot=False,first_name='PRIVATE')),**changes))
            translate.assert_not_called()
        self.bot.send_message.assert_not_awaited();self.assertEqual(self.log.getvalue(),'')
    async def test_photo_without_caption_and_caption_only(self):
        photo=[dict(file_id='synthetic',file_unique_id='synthetic',width=1,height=1)]
        translate=await self.run_route(self.user(text=None,photo=photo));translate.assert_not_called()
        translate=await self.run_route(self.user(message_id=12,text=None,photo=photo,caption='새 공지'))
        self.assertEqual(translate.call_args.args[0],'새 공지')
    async def test_timeout_restart_retries_reply_without_gemini_or_primary(self):
        self.bot.send_message.side_effect=TimedOut('PRIVATE')
        await self.run_route(self.user())
        self.assertEqual(self.user_store.db.execute('SELECT status FROM messages').fetchone()[0],'queued')
        self.user_store.close();self.user_store=app.Store(Path(self.tmp.name)/'user.sqlite3')
        self.engine=Outbox(self.user_store.db,self.key,app.LOGGER,reply_mode=True,allowed_chat=-1009000000002,allowed_thread=7122)
        self.user_cfg.update(store=self.user_store,user_reply_outbox=self.engine)
        self.user_store.db.execute('UPDATE secondary_outbox SET next_attempt_at=0');self.user_store.db.commit()
        self.bot.send_message.side_effect=None
        with patch.object(app,'translate') as gemini:
            await self.engine.tick(self.bot);await app.route_update(self.user(),self.context)
            gemini.assert_not_called()
        self.assertEqual(self.bot.send_message.await_count,2);self.reply.assert_not_awaited()
        self.assertEqual(self.user_store.db.execute('SELECT status FROM messages').fetchone()[0],'sent')
    async def test_disabled_user_route_does_not_process_human(self):
        del self.cfg['user_translation']
        translate=await self.run_route(self.user());translate.assert_not_called()
        self.bot.send_message.assert_not_awaited()
    async def test_legacy_queue_only_reports_metadata_never_sends_payload(self):
        legacy=Outbox(self.store.db,self.key,app.LOGGER)
        self.store.claim(-100123,77);self.store.finish(-100123,77,'sent')
        legacy.enqueue(-100123,77,-1009000000002,7122,[('OLD_TRANSLATION',[])])
        self.cfg['outbox_retention']=True
        await app.start_outbox(self.context.application)
        await __import__('asyncio').sleep(0)
        await app.stop_outbox(self.context.application)
        self.bot.send_message.assert_not_awaited()
        self.assertIsNotNone(self.store.db.execute('SELECT encrypted_payload FROM secondary_outbox').fetchone()[0])
    async def test_user_enqueue_and_queued_status_are_atomic_and_restart_safe(self):
        self.user_store.claim(-1009000000002,99)
        self.engine.enqueue(-1009000000002,99,-1009000000002,7122,[('Synthetic',[])])
        self.assertEqual(self.user_store.db.execute('SELECT status FROM messages').fetchone()[0],'queued')
        self.user_store.close();self.user_store=app.Store(Path(self.tmp.name)/'user.sqlite3')
        engine=Outbox(self.user_store.db,self.key,app.LOGGER,reply_mode=True,allowed_chat=-1009000000002,allowed_thread=7122)
        await engine.tick(self.bot)
        self.assertEqual(self.bot.send_message.call_args.kwargs['reply_parameters'].message_id,99)

    def test_user_startup_requires_ids_key_and_distinct_forward_chat(self):
        env=dict(ENABLE_USER_TRANSLATION_ROUTE='1',USER_TRANSLATION_CHAT_ID='-1009000000002',
            USER_TRANSLATION_THREAD_ID='7122',USER_TRANSLATION_SENDER_ID='900000001',USER_TRANSLATION_OUTBOX_KEY=self.key.decode())
        for key in ('USER_TRANSLATION_CHAT_ID','USER_TRANSLATION_THREAD_ID','USER_TRANSLATION_SENDER_ID','USER_TRANSLATION_OUTBOX_KEY'):
            settings=env.copy();settings.pop(key)
            with patch.dict(os.environ,settings,clear=True):
                with self.assertRaises(app.PreflightFailure):app.preflight_user_translation(-100123,None)
        with patch.dict(os.environ,env,clear=True):
            with self.assertRaises(app.PreflightFailure):app.preflight_user_translation(-100123,dict(test_chat_id=-1009000000002))

    def test_explicit_config_and_disabled_ignore_legacy_settings(self):
        with patch.dict(os.environ,dict(ENABLE_SECONDARY_DELIVERY='1'),clear=True):
            self.assertIsNone(app.preflight_user_translation(-100123,None))
        env=dict(ENABLE_USER_TRANSLATION_ROUTE='1',USER_TRANSLATION_CHAT_ID='-1009000000002',
            USER_TRANSLATION_THREAD_ID='7122',USER_TRANSLATION_SENDER_ID='900000001',USER_TRANSLATION_OUTBOX_KEY=self.key.decode())
        with patch.dict(os.environ,env,clear=True):
            self.assertEqual(app.preflight_user_translation(-100123,None)['sender_id'],900000001)
        with patch.dict(os.environ,{**env,'USER_TRANSLATION_CHAT_ID':'-100123'},clear=True):
            with self.assertRaises(app.PreflightFailure):app.preflight_user_translation(-100123,None)

if __name__=='__main__':unittest.main(verbosity=2)

class MultiTopicTests(UserRouteTests):
    async def test_multi_topic_direct_forward_and_dedupe(self):
        self.user_cfg['thread_ids']=(7122,7121)
        self.engine.allowed_threads=(7122,7121)
        for index,(topic,forward) in enumerate(((7122,False),(7121,False),(7122,True),(7121,True))):
            message=self.user(message_id=40+index,message_thread_id=topic,forward_origin=(
                dict(type='hidden_user',date=0,sender_user_name='PRIVATE') if forward else None))
            (await self.run_route(message)).assert_called_once()
            self.assertEqual(self.bot.send_message.call_args.kwargs['message_thread_id'],topic)
            (await self.run_route(message)).assert_not_called()
        self.assertEqual(self.bot.send_message.await_count,4)

    async def test_multi_topic_pending_restart_preserves_topic(self):
        self.user_cfg['thread_ids']=(7122,7121);self.engine.allowed_threads=(7122,7121)
        self.bot.send_message.side_effect=TimedOut('synthetic')
        await self.run_route(self.user(message_thread_id=7121))
        engine=Outbox(self.user_store.db,self.key,app.LOGGER,reply_mode=True,
                     allowed_chat=-1009000000002,allowed_thread=(7122,7121))
        self.user_store.db.execute('UPDATE secondary_outbox SET next_attempt_at=0');self.user_store.db.commit()
        self.bot.send_message.side_effect=None
        with patch.object(app,'translate') as translate:
            await engine.tick(self.bot)
            translate.assert_not_called()
        self.assertEqual(self.bot.send_message.call_args.kwargs['message_thread_id'],7121)

    def test_plural_config_priority_validation_and_dedup(self):
        env=dict(ENABLE_USER_TRANSLATION_ROUTE='1',USER_TRANSLATION_CHAT_ID='-1009000000002',
                 USER_TRANSLATION_SENDER_ID='900000001',USER_TRANSLATION_THREAD_ID='bad',
                 USER_TRANSLATION_THREAD_IDS='7122,7121,7122',USER_TRANSLATION_OUTBOX_KEY=self.key.decode())
        with patch.dict(os.environ,env,clear=True):
            self.assertEqual(app.preflight_user_translation(-100123,None)['thread_ids'],(7122,7121))
            for value in ('','7122,','0','-1','abc','7122,1.5'):
                os.environ['USER_TRANSLATION_THREAD_IDS']=value
                with self.assertRaises(app.PreflightFailure):
                    app.preflight_user_translation(-100123,None)

    def additional_sender_config(self, **settings):
        env = dict(ENABLE_USER_TRANSLATION_ROUTE='1', USER_TRANSLATION_CHAT_ID='-1009000000002',
                   USER_TRANSLATION_THREAD_IDS='7122,7121', USER_TRANSLATION_SENDER_ID='900000001',
                   USER_TRANSLATION_OUTBOX_KEY=self.key.decode())
        env.update(settings)
        with patch.dict(os.environ, env, clear=True):
            return app.preflight_user_translation(-100123, None)

    async def test_additional_sender_only_translates_in_configured_topic(self):
        self.user_cfg.update(self.additional_sender_config(
            USER_TRANSLATION_ADDITIONAL_SENDERS='7121:900000002'))
        self.engine.allowed_threads = (7122, 7121)
        original = dict(type='user', date=0,
                        sender_user=dict(id=999, is_bot=False, first_name='Synthetic'))
        for index, (topic, sender, origin) in enumerate((
                (7121, 900000001, None), (7122, 900000001, None),
                (7121, 900000002, None), (7121, 900000002, original))):
            message_id = 100 + index
            message = self.user(message_id=message_id, message_thread_id=topic, forward_origin=origin,
                                **{'from': dict(id=sender, is_bot=False, first_name='Synthetic')})
            (await self.run_route(message)).assert_called_once()
            kwargs = self.bot.send_message.call_args.kwargs
            self.assertEqual(kwargs['message_thread_id'], topic)
            self.assertEqual(kwargs['reply_parameters'].message_id, message_id)

        allowed_origin = dict(type='user', date=0,
                              sender_user=dict(id=900000002, is_bot=False, first_name='Synthetic'))
        for index, (topic, sender, is_bot) in enumerate((
                (7122, 900000002, False), (826, 900000002, False), (826, 900000001, False),
                (7121, 999, False), (7122, 999, False), (7121, 900000002, True))):
            message = self.user(message_id=200 + index, message_thread_id=topic, forward_origin=allowed_origin,
                                **{'from': dict(id=sender, is_bot=is_bot, first_name='Synthetic')})
            (await self.run_route(message)).assert_not_called()
        self.assertEqual(self.bot.send_message.await_count, 4)
        self.assertEqual(self.user_store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 4)

    def test_additional_senders_parse_pairs_and_default_to_existing_sender(self):
        cfg = self.additional_sender_config()
        extra = self.user(message_thread_id=7121,
                          **{'from': dict(id=900000002, is_bot=False, first_name='Synthetic')}).message
        self.assertFalse(app.user_translation_allowed(extra, cfg))
        self.assertTrue(app.user_translation_allowed(self.user(message_thread_id=7121).message, cfg))
        self.assertEqual(self.additional_sender_config(
            USER_TRANSLATION_ADDITIONAL_SENDERS=' ')['additional_senders'], frozenset())
        cfg = self.additional_sender_config(
            USER_TRANSLATION_ADDITIONAL_SENDERS='7121:900000002, 7122 : 1001, 7121:900000002')
        self.assertEqual(cfg['additional_senders'], {(7121, 900000002), (7122, 1001)})

    def test_invalid_additional_sender_settings_fail_preflight(self):
        for value in ('7121', '7121:0', '7121:-1', '7121:user', '7121:1.5', '7122:1:',
                      '0:123', '-7121:123', '826:123', '7121:123,', '7121:123,826:123'):
            with self.subTest(value=value), self.assertRaisesRegex(
                    app.PreflightFailure, 'invalid_user_translation_additional_senders'):
                self.additional_sender_config(USER_TRANSLATION_ADDITIONAL_SENDERS=value)
