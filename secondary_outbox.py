"""Encrypted secondary outbox with non-destructive escalation. No plaintext or exception logging."""
import asyncio
import json
import time
from cryptography.fernet import Fernet
from telegram import MessageEntity, ReplyParameters
from telegram.error import BadRequest, NetworkError, RetryAfter

ESCALATION_THRESHOLD = 86400
TTL = ESCALATION_THRESHOLD  # Compatibility name; never a payload deletion TTL.
BACKOFF = (2, 10, 30, 120, 600)


def ensure_escalation_schema(db):
    columns = {row[1] for row in db.execute('PRAGMA table_info(secondary_outbox)')}
    for name, definition in {'escalated_at':'REAL', 'failure_reason':'TEXT',
            'alert_sent':'INTEGER DEFAULT 0', 'alert_next_at':'REAL DEFAULT 0',
            'recovery_alert_sent':'INTEGER DEFAULT 0', 'recovery_alert_next_at':'REAL DEFAULT 0'}.items():
        if name not in columns:
            db.execute('ALTER TABLE secondary_outbox ADD COLUMN '+name+' '+definition)
    db.commit()


def expire_payloads(db, logger):
    """Compatibility entry point: escalate overdue rows without erasing any payload."""
    ensure_escalation_schema(db)
    now = time.time()
    rows = db.execute("SELECT source_message_id FROM secondary_outbox WHERE encrypted_payload IS NOT NULL AND escalated_at IS NULL AND created_at<=?", (now-ESCALATION_THRESHOLD,)).fetchall()
    with db:
        db.execute("UPDATE secondary_outbox SET status='escalated',admin_escalation=1,escalated_at=?,failure_reason='threshold_exceeded' WHERE encrypted_payload IS NOT NULL AND escalated_at IS NULL AND created_at<=?", (now,now-ESCALATION_THRESHOLD))
    for (source_id,) in rows:
        logger.error('status=escalated source_message_id=%d destination=secondary', source_id)


async def retention_only(db, logger, bot=None, admin_alert=None):
    reporter = AlertReporter(db, logger, admin_alert)
    while True:
        try:
            expire_payloads(db, logger)
            if bot is not None:
                await reporter.send_alerts(bot)
        except Exception:
            logger.error('status=outbox_retention_failure destination=secondary')
        await asyncio.sleep(1)


class Outbox:
    def __init__(self, db, key, logger, admin_alert=None, reply_mode=False, allowed_chat=None, allowed_thread=None):
        self.reply_mode, self.allowed_chat, self.allowed_thread = reply_mode, allowed_chat, allowed_thread
        self.allowed_threads = (allowed_thread,) if isinstance(allowed_thread, int) else tuple(allowed_thread or ())
        self.db, self.cipher, self.logger = db, Fernet(key), logger
        self.admin_alert = admin_alert
        self.lock = asyncio.Lock()
        db.execute('PRAGMA secure_delete=ON')
        db.execute('''CREATE TABLE IF NOT EXISTS secondary_outbox (
            source_chat_id INTEGER, source_message_id INTEGER, part_index INTEGER,
            secondary_chat_id INTEGER, secondary_thread_id INTEGER,
            encrypted_payload BLOB, status TEXT, attempt_count INTEGER DEFAULT 0,
            created_at REAL, last_attempt_at REAL, next_attempt_at REAL,
            secondary_message_id INTEGER, retryable INTEGER DEFAULT 1,
            possible_duplicate INTEGER DEFAULT 0, admin_escalation INTEGER DEFAULT 0,
            PRIMARY KEY(source_chat_id,source_message_id,part_index,secondary_chat_id,secondary_thread_id))''')
        ensure_escalation_schema(db)
        db.execute('CREATE TABLE IF NOT EXISTS outbox_key_check (token BLOB)')
        check = db.execute('SELECT token FROM outbox_key_check').fetchone()
        if check:
            if self.cipher.decrypt(check[0]) != b'notice-outbox-v1':
                raise ValueError('Invalid outbox key')
        else:
            db.execute('INSERT INTO outbox_key_check VALUES (?)',(self.cipher.encrypt(b'notice-outbox-v1'),))
        db.execute("UPDATE secondary_outbox SET status=CASE WHEN escalated_at IS NULL THEN 'pending' ELSE 'escalated' END, possible_duplicate=1 WHERE status='sending'")
        db.commit()

    def enqueue(self, chat, source, destination, thread, parts):
        now = time.time()
        with self.db:
            for index, (text, entities) in enumerate(parts):
                payload = self.cipher.encrypt(json.dumps(dict(text=text,entities=[e.to_dict() for e in entities])).encode())
                self.db.execute('''INSERT OR IGNORE INTO secondary_outbox
                    (source_chat_id,source_message_id,part_index,secondary_chat_id,secondary_thread_id,
                     encrypted_payload,status,created_at,next_attempt_at)
                     VALUES (?,?,?,?,?,?,'pending',?,?)''', (chat,source,index,destination,thread or 0,payload,now,now))
            if self.reply_mode:
                self.db.execute("UPDATE messages SET status='queued' WHERE chat_id=? AND source_message_id=?",(chat,source))

    def update(self, row, **fields):
        identity = tuple(row[k] for k in ('source_chat_id','source_message_id','part_index','secondary_chat_id','secondary_thread_id'))
        with self.db:
            self.db.execute('UPDATE secondary_outbox SET '+','.join(k+'=?' for k in fields)+
                ' WHERE source_chat_id=? AND source_message_id=? AND part_index=? AND secondary_chat_id=? AND secondary_thread_id=?',
                (*fields.values(),*identity))

    def log(self,row,status):
        self.logger.info('status=%s source_message_id=%d destination=%s possible_duplicate=%s',
                         status,row['source_message_id'],'user_translation' if self.reply_mode else 'secondary',str(bool(row['possible_duplicate'])).lower())

    async def tick(self, bot):
        async with self.lock:
            expire_payloads(self.db, self.logger)
            await self.send_alerts(bot)
            cursor=self.db.execute("SELECT * FROM secondary_outbox WHERE status!='sent' AND encrypted_payload IS NOT NULL ORDER BY created_at,part_index")
            columns=[d[0] for d in cursor.description]
            rows=[dict(zip(columns,r)) for r in cursor.fetchall()]
            for row in rows:
                now=time.time()
                if not row['retryable']:
                    continue
                primary=self.db.execute('SELECT status FROM messages WHERE chat_id=? AND source_message_id=?',
                    (row['source_chat_id'],row['source_message_id'])).fetchone()
                if primary and primary[0] in ('processing','sending'):
                    continue
                if not primary or primary[0] not in (('queued','partial','sent','uncertain') if self.reply_mode else ('sent','uncertain')):
                    self.escalate(row,'primary_incomplete',retryable=0)
                    self.log(row,'admin_escalation_primary')
                    continue
                if row['next_attempt_at'] > now:
                    continue
                # Earlier split parts must finish first.
                earlier=self.db.execute('''SELECT 1 FROM secondary_outbox WHERE source_chat_id=? AND source_message_id=?
                    AND secondary_chat_id=? AND secondary_thread_id=? AND part_index<? AND status!='sent' LIMIT 1''',
                    (row['source_chat_id'],row['source_message_id'],row['secondary_chat_id'],row['secondary_thread_id'],row['part_index'])).fetchone()
                if earlier: continue
                if self.reply_mode and (row['source_chat_id'] != self.allowed_chat or row['secondary_chat_id'] != self.allowed_chat or row['secondary_thread_id'] not in self.allowed_threads):
                    self.escalate(row,'primary_incomplete',retryable=0)
                    continue
                try:
                    payload=json.loads(self.cipher.decrypt(row['encrypted_payload']))
                except Exception:
                    self.escalate(row,'payload_unavailable',retryable=0)
                    self.log(row,'admin_escalation_payload')
                    continue
                attempt=row['attempt_count']+1
                self.update(row,status='sending',attempt_count=attempt,last_attempt_at=now)
                kwargs=dict(chat_id=row['secondary_chat_id'],text=payload['text'],
                            entities=[MessageEntity.de_json(e,None) for e in payload['entities']] or None,
                            disable_web_page_preview=True)
                if row['secondary_thread_id']: kwargs['message_thread_id']=row['secondary_thread_id']
                if self.reply_mode:
                    kwargs['reply_parameters']=ReplyParameters(message_id=row['source_message_id'],allow_sending_without_reply=False)
                try:
                    sent=await asyncio.wait_for(bot.send_message(**kwargs),timeout=30)
                except Exception as exc:
                    retryable=isinstance(exc,(NetworkError,RetryAfter,TimeoutError)) and not isinstance(exc,BadRequest)
                    delay=BACKOFF[min(attempt-1,len(BACKOFF)-1)]
                    if isinstance(exc,RetryAfter):
                        after=exc.retry_after
                        delay=max(delay,after.total_seconds() if hasattr(after,'total_seconds') else float(after))
                    duplicate=int(row['possible_duplicate'] or isinstance(exc,(NetworkError,TimeoutError)))
                    self.update(row,status='escalated' if row['escalated_at'] else 'failed',retryable=int(retryable),next_attempt_at=time.time()+delay,
                                possible_duplicate=duplicate)
                    if not retryable:
                        self.escalate(row,'permanent_delivery_failure',retryable=0)
                    row['possible_duplicate']=duplicate
                    self.log(row,'retrying' if retryable else 'admin_escalation_permanent')
                else:
                    self.update(row,status='sent',secondary_message_id=sent.message_id,encrypted_payload=None,retryable=0)
                    if self.reply_mode:
                        remaining=self.db.execute("SELECT 1 FROM secondary_outbox WHERE source_chat_id=? AND source_message_id=? AND status!='sent' LIMIT 1",(row['source_chat_id'],row['source_message_id'])).fetchone()
                        with self.db:
                            self.db.execute("UPDATE messages SET status=?,translated_message_id=? WHERE chat_id=? AND source_message_id=?",('partial' if remaining else 'sent',sent.message_id,row['source_chat_id'],row['source_message_id']))
                    self.log(row,'sent')

    def escalate(self, row, reason, retryable):
        self.update(row,status='escalated',admin_escalation=1,
                    escalated_at=row['escalated_at'] or time.time(),failure_reason=reason,retryable=retryable)

    def resolve(self, identity, action):
        """Trusted operator-only API, not a Telegram command. Full row identity required."""
        if action not in ('resolved','discarded'):
            raise ValueError('Explicit resolution required')
        with self.db:
            self.db.execute("UPDATE secondary_outbox SET status=?,encrypted_payload=NULL,retryable=0 WHERE source_chat_id=? AND source_message_id=? AND part_index=? AND secondary_chat_id=? AND secondary_thread_id=?", (action,*identity))

    async def send_alerts(self, bot):
        if self.admin_alert is None:
            return
        cursor=self.db.execute("SELECT * FROM secondary_outbox WHERE escalated_at IS NOT NULL AND status NOT IN ('resolved','discarded') AND ((alert_sent=0 AND alert_next_at<=?) OR (alert_sent=1 AND status='sent' AND recovery_alert_sent=0 AND recovery_alert_next_at<=?))",(time.time(),time.time()))
        columns=[d[0] for d in cursor.description]
        for values in cursor.fetchall():
            row=dict(zip(columns,values))
            recovery = bool(row['alert_sent'] and row['status']=='sent')
            reason=row['failure_reason'] if row['failure_reason'] in ('threshold_exceeded','primary_incomplete','payload_unavailable','permanent_delivery_failure') else 'unknown'
            if recovery:
                reason="delivery_recovered"
            stage="secondary_recovery" if recovery else "secondary_delivery"
            destination="user_translation" if getattr(self,"reply_mode",False) else "secondary"
            text=(f"source_message_id={int(row['source_message_id'])} destination={destination} "
                  f"stage={stage} reason={reason} attempt_count={int(row['attempt_count'])} "
                  f"possible_duplicate={str(bool(row['possible_duplicate'])).lower()} escalated_at={float(row['escalated_at'])}")
            kwargs=dict(chat_id=self.admin_alert['chat_id'],text=text,disable_web_page_preview=True)
            if self.admin_alert['thread_id'] is not None:
                kwargs['message_thread_id']=self.admin_alert['thread_id']
            try:
                await asyncio.wait_for(bot.send_message(**kwargs),timeout=10)
            except Exception:
                self.update(row,**{("recovery_alert_next_at" if recovery else "alert_next_at"):time.time()+60})
                self.logger.error('status=admin_alert_failed source_message_id=%d destination=secondary',row['source_message_id'])
            else:
                self.update(row,**{("recovery_alert_sent" if recovery else "alert_sent"):1})

    async def run(self, bot):
        while True:
            try:
                await self.tick(bot)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.error('status=outbox_worker_failure destination=secondary')
            await asyncio.sleep(1)


class AlertReporter:
    """Metadata-only reporting for disabled delivery; no decryption key required."""
    def __init__(self, db, logger, admin_alert):
        self.db, self.logger, self.admin_alert = db, logger, admin_alert

    update = Outbox.update
    send_alerts = Outbox.send_alerts
