"""Legacy schema migration, metadata preservation and operator alert final checks."""
import json
import logging
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from secondary_outbox import Outbox, TTL
from cryptography.fernet import Fernet, InvalidToken
from dev import test_secondary_outbox as base

class FinalTests(unittest.IsolatedAsyncioTestCase):
    setUp=base.OutboxTests.setUp
    tearDown=base.OutboxTests.tearDown
    row=base.OutboxTests.row
    restart=base.OutboxTests.restart
    due=base.OutboxTests.due
    async def test_alert_once_and_recovery_once_persist_across_restart(self):
        self.outbox.admin_alert=dict(chat_id=9000000030,thread_id=None)
        self.store.db.execute('UPDATE secondary_outbox SET created_at=0');self.store.db.commit()
        self.bot.send_message.side_effect=__import__('telegram').error.TimedOut('PRIVATE')
        await self.outbox.tick(self.bot) # alert success is deliberately failed too
        self.bot.send_message.side_effect=None
        self.store.db.execute('UPDATE secondary_outbox SET alert_next_at=0');self.store.db.commit()
        await self.outbox.send_alerts(self.bot)
        self.assertEqual(self.row()['alert_sent'],1)
        self.due();await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['status'],'sent')
        await self.outbox.send_alerts(self.bot)
        self.assertEqual(self.row()['recovery_alert_sent'],1)
        self.assertIn('stage=secondary_recovery',self.bot.send_message.call_args.kwargs['text'])
        count=self.bot.send_message.await_count
        self.restart();self.outbox.admin_alert=dict(chat_id=9000000030,thread_id=None)
        await self.outbox.send_alerts(self.bot)
        self.assertEqual(self.bot.send_message.await_count,count)
    async def test_normal_delivery_has_no_admin_alert(self):
        self.outbox.admin_alert=dict(chat_id=9000000030,thread_id=None)
        await self.outbox.tick(self.bot);await self.outbox.send_alerts(self.bot)
        self.assertEqual(self.bot.send_message.await_count,1)
        self.assertEqual(self.bot.send_message.call_args.kwargs['chat_id'],-456)
    async def test_alert_retry_throttled(self):
        self.outbox.admin_alert=dict(chat_id=9000000030,thread_id=None)
        self.store.db.execute('UPDATE secondary_outbox SET created_at=0');self.store.db.commit()
        from secondary_outbox import expire_payloads
        expire_payloads(self.store.db,self.outbox.logger)
        self.bot.send_message.side_effect=RuntimeError('PRIVATE')
        await self.outbox.send_alerts(self.bot);await self.outbox.send_alerts(self.bot)
        self.assertEqual(self.bot.send_message.await_count,1)
    async def test_recovery_alert_failure_never_downgrades_delivery(self):
        self.outbox.admin_alert=dict(chat_id=9000000030,thread_id=None)
        self.store.db.execute("UPDATE secondary_outbox SET escalated_at=1,alert_sent=1,admin_escalation=1");self.store.db.commit()
        await self.outbox.tick(self.bot)
        self.assertEqual(self.row()['status'],'sent')
        self.bot.send_message.side_effect=RuntimeError('PRIVATE')
        await self.outbox.send_alerts(self.bot)
        self.assertEqual(self.row()['status'],'sent')
        self.assertIsNone(self.row()['encrypted_payload'])
        self.assertEqual(self.row()['recovery_alert_sent'],0)

    def test_corrupt_key_check_fails_without_deleting_payload(self):
        before=self.row()['encrypted_payload']
        self.store.db.execute("UPDATE outbox_key_check SET token=?",(b'corrupt',));self.store.db.commit()
        with self.assertRaises(InvalidToken):Outbox(self.store.db,self.key,logging.getLogger('test'))
        self.assertEqual(self.row()['encrypted_payload'],before)
    def test_db_permissions(self):
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode),0o600)

class MigrationTests(unittest.TestCase):
    def test_existing_v1_ledger_is_preserved_exactly_and_upgrade_is_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'messages.sqlite3'
            db=sqlite3.connect(path)
            db.execute('''CREATE TABLE messages(chat_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
                translated_message_id INTEGER,status TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(chat_id,source_message_id))''')
            for index,status in enumerate(('sent','failed','partial','uncertain','rate_limited')):
                db.execute('INSERT INTO messages(chat_id,source_message_id,translated_message_id,status) VALUES (-123,?,?,?)',(index,100+index,status))
            db.commit();before=db.execute('SELECT * FROM messages ORDER BY source_message_id').fetchall();db.close()
            key=Fernet.generate_key()
            for _ in range(2):
                store=app.Store(path);Outbox(store.db,key,logging.getLogger('test'))
                self.assertEqual(store.db.execute('SELECT * FROM messages ORDER BY source_message_id').fetchall(),before)
                self.assertTrue(all(store.contains(-123,index) for index in range(5)))
                store.close()

    def test_previous_outbox_schema_upgrade_retains_ciphertext(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'legacy.sqlite3'
            store=app.Store(path)
            key=Fernet.generate_key()
            engine=Outbox(store.db,key,logging.getLogger('test'))
            store.claim(-123,1);store.finish(-123,1,'sent',9)
            engine.enqueue(-123,1,-456,7,[('synthetic translation',[])])
            before=store.db.execute('SELECT encrypted_payload FROM secondary_outbox').fetchone()[0]
            for column in ('escalated_at','failure_reason','alert_sent','alert_next_at','recovery_alert_sent','recovery_alert_next_at'):
                store.db.execute('ALTER TABLE secondary_outbox DROP COLUMN '+column)
            store.db.commit();store.close()
            store=app.Store(path)
            Outbox(store.db,key,logging.getLogger('test'))
            self.assertEqual(store.db.execute('SELECT encrypted_payload FROM secondary_outbox').fetchone()[0],before)
            self.assertEqual(json.loads(Fernet(key).decrypt(before))['text'],'synthetic translation')
            store.close()

if __name__=='__main__':unittest.main(verbosity=2)
