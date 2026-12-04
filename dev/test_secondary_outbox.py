"""Durable retry, crash recovery, encrypted retention and lifecycle tests, offline."""
import asyncio
import io
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from secondary_outbox import Outbox, BACKOFF, TTL
from cryptography.fernet import Fernet, InvalidToken
from telegram import MessageEntity
from telegram.error import TimedOut, RetryAfter, BadRequest

class OutboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/'synthetic.sqlite3'
        self.key=Fernet.generate_key()
        self.store=app.Store(self.path)
        self.store.claim(-123,1)
        self.store.finish(-123,1,'sent',9)
        self.outbox=Outbox(self.store.db,self.key,logging.getLogger('synthetic-outbox'))
        self.bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)))
        self.text='PRIVATE_TRANSLATION https://private.invalid @private 010-0000-0000'
        self.outbox.enqueue(-123,1,-456,7,[(self.text,[MessageEntity('spoiler',0,7)])])
    def tearDown(self):
        self.store.close(); self.temp.cleanup()
    def row(self):
        cursor=self.store.db.execute('SELECT * FROM secondary_outbox')
        return dict(zip([c[0] for c in cursor.description],cursor.fetchone()))
    def due(self):
        self.store.db.execute('UPDATE secondary_outbox SET next_attempt_at=0');self.store.db.commit()
    def restart(self):
        self.store.close(); self.store=app.Store(self.path)
        self.outbox=Outbox(self.store.db,self.key,logging.getLogger('synthetic-outbox'))
    async def test_encrypted_pending_then_success_erases_payload(self):
        row=self.row()
        self.assertNotIn(self.text.encode(),row['encrypted_payload'])
        self.assertEqual(row['status'],'pending')
        self.assertNotIn(self.text.encode(),self.path.read_bytes())
        await self.outbox.tick(self.bot)
        self.assertEqual(self.bot.send_message.call_args.kwargs['text'],self.text)
        self.assertEqual(self.bot.send_message.call_args.kwargs['entities'][0].type,'spoiler')
        self.assertIsNone(self.row()['encrypted_payload'])
        self.assertEqual(self.row()['secondary_message_id'],10)
        await self.outbox.tick(self.bot)
        self.assertEqual(self.bot.send_message.await_count,1)
    async def test_retryable_failure_restart_does_not_call_primary_or_gemini(self):
        self.bot.send_message.side_effect=TimedOut('PRIVATE_EXCEPTION')
        await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['possible_duplicate'],1)
        self.restart();self.due()
        self.bot.send_message.side_effect=None
        with patch.object(app,'translate') as gemini,patch.object(app,'send_once_more') as primary:
            await self.outbox.tick(self.bot)
            gemini.assert_not_called();primary.assert_not_called()
        self.assertEqual(self.row()['status'],'sent')
        self.assertEqual(self.row()['attempt_count'],2)
        self.assertEqual(self.store.db.execute('SELECT status FROM messages').fetchone()[0],'sent')
    async def test_pending_restart(self):
        self.restart();await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['status'],'sent')
    async def test_crash_during_sending_is_retryable(self):
        self.store.db.execute("UPDATE secondary_outbox SET status='sending',attempt_count=1");self.store.db.commit()
        self.restart();await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['possible_duplicate'],1)
        self.assertEqual(self.row()['attempt_count'],2)
    async def test_backoff_without_attempt_limit(self):
        self.bot.send_message.side_effect=TimedOut('PRIVATE')
        for index in range(7):
            self.due();before=time.time();await self.outbox.tick(self.bot)
            row=self.row()
            self.assertEqual(row['attempt_count'],index+1)
            self.assertGreaterEqual(row['next_attempt_at'],before+BACKOFF[min(index,4)])
        self.bot.send_message.side_effect=None;self.due();await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['status'],'sent')
    async def test_threshold_escalates_and_retains_payload(self):
        self.store.db.execute('UPDATE secondary_outbox SET created_at=?',(time.time()-TTL-1,));self.store.db.commit()
        self.bot.send_message.side_effect=TimedOut('PRIVATE')
        await self.outbox.tick(self.bot)
        row=self.row();self.assertEqual(row['admin_escalation'],1)
        self.assertEqual(row['status'],'escalated');self.assertIsNotNone(row['encrypted_payload'])
        self.assertIsNotNone(row['escalated_at'])
    async def test_permanent_failure_escalates_and_never_expires(self):
        self.bot.send_message.side_effect=BadRequest('PRIVATE')
        await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['retryable'],0);self.assertEqual(self.row()['admin_escalation'],1)
        self.store.db.execute('UPDATE secondary_outbox SET created_at=?',(time.time()-TTL-1,));self.store.db.commit()
        await self.outbox.tick(self.bot);self.assertIsNotNone(self.row()['encrypted_payload'])
    async def test_key_mismatch_detected_without_discarding_pending(self):
        with self.assertRaises(InvalidToken):
            Outbox(self.store.db,Fernet.generate_key(),logging.getLogger('synthetic-outbox'))
        self.assertIsNotNone(self.row()['encrypted_payload'])
    async def test_primary_inflight_defers_secondary(self):
        self.store.finish(-123,1,'sending')
        await self.outbox.tick(self.bot);self.bot.send_message.assert_not_awaited()
        self.restart() # Original primary recovery records uncertain, but does not resend it.
        await self.outbox.tick(self.bot);self.bot.send_message.assert_awaited_once()
    async def test_concurrent_drains_never_send_same_row_twice(self):
        await asyncio.gather(self.outbox.tick(self.bot),self.outbox.tick(self.bot))
        self.assertEqual(self.bot.send_message.await_count,1)
    async def test_cancellation_preserves_sending_for_restart(self):
        self.bot.send_message.side_effect=asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['status'],'sending')
        self.restart();self.bot.send_message.side_effect=None
        await self.outbox.tick(self.bot);self.assertEqual(self.row()['status'],'sent')
    async def test_disabled_restart_keeps_overdue_payload_without_sending(self):
        self.store.db.execute('UPDATE secondary_outbox SET created_at=?',(time.time()-TTL-1,));self.store.db.commit()
        self.store.close();self.store=app.Store(self.path)
        self.assertIsNotNone(self.row()['encrypted_payload'])
        self.assertEqual(self.row()['admin_escalation'],1)
        self.bot.send_message.assert_not_awaited()

    async def test_background_lifecycle_recovers_and_stops_before_store_close(self):
        import asyncio
        application=SimpleNamespace(bot=self.bot,bot_data=dict(store=self.store,user_translation=dict(user_reply_outbox=self.outbox)))
        await app.start_outbox(application)
        for _ in range(10):
            await asyncio.sleep(0)
            if self.row()['status']=='sent':break
        await app.stop_outbox(application)
        self.assertEqual(self.row()['status'],'sent')
        self.assertNotIn('outbox_task',application.bot_data)

    async def test_duplicate_enqueue_does_not_replace_sent_payload(self):
        await self.outbox.tick(self.bot)
        self.outbox.enqueue(-123,1,-456,7,[('Different translation',[])])
        await self.outbox.tick(self.bot)
        self.assertIsNone(self.row()['encrypted_payload'])
        self.assertEqual(self.bot.send_message.await_count,1)

    async def test_escalated_restart_can_deliver_and_clear_payload(self):
        self.store.db.execute('UPDATE secondary_outbox SET created_at=?',(time.time()-TTL*30,));self.store.db.commit()
        self.restart()
        self.assertEqual(self.row()['status'],'escalated')
        self.assertIsNotNone(self.row()['encrypted_payload'])
        await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['status'],'sent')
        self.assertIsNone(self.row()['encrypted_payload'])

    async def test_admin_alert_success_and_failure_are_delivery_independent(self):
        from secondary_outbox import expire_payloads
        self.outbox.admin_alert=dict(chat_id=-999,thread_id=3)
        self.store.db.execute('UPDATE secondary_outbox SET created_at=?',(time.time()-TTL-1,));self.store.db.commit()
        expire_payloads(self.store.db,self.outbox.logger)
        before=self.row()
        self.bot.send_message.side_effect=TimedOut('PRIVATE')
        await self.outbox.send_alerts(self.bot)
        after=self.row()
        for key in ('status','encrypted_payload','attempt_count','secondary_message_id'):
            self.assertEqual(before[key],after[key])
        self.assertEqual(after['alert_sent'],0)
        self.store.db.execute('UPDATE secondary_outbox SET alert_next_at=0');self.store.db.commit()
        self.bot.send_message.side_effect=None
        await self.outbox.send_alerts(self.bot)
        self.assertEqual(self.row()['alert_sent'],1)
        alert=self.bot.send_message.call_args.kwargs['text']
        for private in ('PRIVATE_TRANSLATION','private.invalid','010-0000-0000','@private'):
            self.assertNotIn(private,alert)
        self.assertEqual(set(field.split('=')[0] for field in alert.split()),
            {'source_message_id','destination','stage','reason','attempt_count','possible_duplicate','escalated_at'})
        self.assertEqual(self.row()['encrypted_payload'],before['encrypted_payload'])

    def test_explicit_resolution_or_discard_is_required_for_payload_removal(self):
        from secondary_outbox import expire_payloads
        self.store.db.execute('UPDATE secondary_outbox SET created_at=?',(time.time()-TTL*365,));self.store.db.commit()
        expire_payloads(self.store.db,self.outbox.logger)
        self.assertIsNotNone(self.row()['encrypted_payload'])
        with self.assertRaises(ValueError):self.outbox.resolve((-123,1,0,-456,7),'automatic')
        self.outbox.resolve((-123,1,0,-456,7),'resolved')
        self.assertIsNone(self.row()['encrypted_payload'])
        self.outbox.enqueue(-123,2,-456,7,[('synthetic',[])])
        self.outbox.resolve((-123,2,0,-456,7),'discarded')
        self.assertEqual(self.store.db.execute('SELECT status,encrypted_payload FROM secondary_outbox WHERE source_message_id=2').fetchone(),('discarded',None))

    def test_admin_alert_config_is_opt_in(self):
        with patch.dict(os.environ,{},clear=True):self.assertIsNone(app.preflight_admin_alert())
        with patch.dict(os.environ,dict(ENABLE_ADMIN_ALERT='1',ADMIN_ALERT_CHAT_ID='-999'),clear=True):
            self.assertEqual(app.preflight_admin_alert(),dict(chat_id=-999,thread_id=None))
        with patch.dict(os.environ,dict(ENABLE_ADMIN_ALERT='1'),clear=True):
            with self.assertRaises(app.PreflightFailure):app.preflight_admin_alert()

    def test_startup_key_required_only_when_enabled(self):
        for key in ('','invalid'):
            with patch.dict(os.environ,dict(ENABLE_USER_TRANSLATION_ROUTE='1',USER_TRANSLATION_CHAT_ID='-456',USER_TRANSLATION_THREAD_ID='7',USER_TRANSLATION_SENDER_ID='123',USER_TRANSLATION_OUTBOX_KEY=key),clear=True):
                with self.assertRaises(app.PreflightFailure):app.preflight_user_translation(-999,None)
        with patch.dict(os.environ,{'ENABLE_SECONDARY_DELIVERY':'0'},clear=True):
            self.assertIsNone(app.preflight_user_translation(-999,None))

if __name__=='__main__':unittest.main(verbosity=2)
