"""Offline clickable translated labels, UTF-16 spans and encrypted delivery."""
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch
import unittest
from telegram import MessageEntity
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from dev import test_regression as base
from dev import test_bot_commands as commands

class TextLinkTests(unittest.IsolatedAsyncioTestCase):
    setUp=base.FlowTests.setUp
    tearDown=base.FlowTests.tearDown
    update=base.FlowTests.update
    run_flow=base.FlowTests.run_flow
    def entity(self,text,label,url='https://example.invalid/private'):
        return dict(commands.CommandTests.entity(self,text,label,'text_link'),url=url)

    async def test_text_and_video_caption(self):
        for index,caption in enumerate((False,True)):
            text='공지 확인해주세요'
            entities=[self.entity(text,'확인해주세요')]
            fields=dict(message_id=30+index,text=text,entities=entities)
            if caption:
                fields.update(text=None,entities=[],caption=text,caption_entities=entities,
                              video=dict(file_id='synthetic',file_unique_id='synthetic',width=1,height=1,duration=1))
            translated='Please __TEXT_LINK_START_0__check here__TEXT_LINK_END_0__'
            mocked=await self.run_flow(self.update(**fields),translated)
            self.assertNotIn('example.invalid',mocked.call_args.args[0])
            kwargs=self.reply.call_args.kwargs
            entity=kwargs['entities'][0]
            self.assertEqual(entity.url,entities[0]['url'])
            self.assertEqual(self.reply.call_args.args[0],'Please check here')
            self.assertEqual(entity.offset,7)
            self.assertEqual(entity.length,10)
            self.assertNotIn('example.invalid',self.log.getvalue())

    async def test_multiple_links_emoji_quote_and_formatting(self):
        text='😀 공지 첫링크 둘링크'
        entities=[self.entity(text,'첫링크','https://example.invalid/one'),
                  self.entity(text,'둘링크','https://example.invalid/two'),
                  dict(type='blockquote',offset=0,length=13),dict(type='bold',offset=0,length=2)]
        await self.run_flow(self.update(text=text,entities=entities),
            '😀 __TEXT_LINK_START_0__First__TEXT_LINK_END_0__ __TEXT_LINK_START_1__Second__TEXT_LINK_END_1__')
        spans=self.reply.call_args.kwargs['entities']
        self.assertEqual([(e.offset,e.length,e.url) for e in spans],
                         [(3,5,'https://example.invalid/one'),(9,6,'https://example.invalid/two')])

    async def test_bad_markers_fail_without_send_or_success(self):
        for index,result in enumerate(('Missing','__TEXT_LINK_START_0__x',
            '__TEXT_LINK_START_0____TEXT_LINK_END_0__',
            '__TEXT_LINK_END_0__x__TEXT_LINK_START_0__',
            '__TEXT_LINK_START_0__x__TEXT_LINK_END_0____TEXT_LINK_END_0__')):
            await self.run_flow(self.update(message_id=50+index,entities=[self.entity('오늘 회의가 있습니다.','오늘')]),result)
            self.assertEqual(self.store.db.execute('SELECT status FROM messages WHERE source_message_id=?',(50+index,)).fetchone()[0],'failed')
        self.reply.assert_not_awaited()

    def test_spoiler_and_link_offsets(self):
        text='😀 비밀 링크'
        es=[MessageEntity.de_json(self.entity(text,'링크'),None),MessageEntity('spoiler',3,5)]
        marked,adjusted,urls=app.mask_text_links(text,es)
        masked,count=app.mask_spoilers(marked,adjusted)
        restored,spoilers=app.restore_spoilers(masked,count)
        final,entities=app.restore_text_links(restored,urls,spoilers)
        self.assertEqual(final,text)
        self.assertEqual([(e.type,e.offset,e.length) for e in entities],[('spoiler',3,5),('text_link',6,2)])

    def test_split_preserves_url(self):
        parts=app.split_reply('abcdef',[MessageEntity('text_link',0,6,url='https://example.invalid')],limit=3)
        self.assertEqual([spans[0].url for _,spans in parts],['https://example.invalid']*2)

    async def test_custom_emoji_and_url_protection_with_link(self):
        text='😀 공지 링크 https://example.invalid/plain'
        entities=[self.entity(text,'링크'),dict(type='custom_emoji',offset=0,length=2,custom_emoji_id='unknown')]
        mocked=await self.run_flow(self.update(text=text,entities=entities),
            'Notice __TEXT_LINK_START_0__Link__TEXT_LINK_END_0__ __URL_0__')
        self.assertNotIn('https://',mocked.call_args.args[0])
        self.assertIn('https://example.invalid/plain',self.reply.call_args.args[0])
        self.assertEqual(self.reply.call_args.kwargs['entities'][0].url,'https://example.invalid/private')

    async def test_encrypted_outbox_restart_preserves_clickable_url(self):
        from cryptography.fernet import Fernet
        from secondary_outbox import Outbox
        from telegram.error import TimedOut
        from types import SimpleNamespace
        key=Fernet.generate_key()
        engine=Outbox(self.store.db,key,app.LOGGER,reply_mode=True,allowed_chat=-100123,allowed_thread=(824,825,7))
        bot=SimpleNamespace(send_message=AsyncMock(side_effect=TimedOut('synthetic')))
        self.cfg.update(user_reply_outbox=engine,reply_bot=bot)
        await self.run_flow(self.update(entities=[self.entity('오늘 회의가 있습니다.','오늘')]),
                            '__TEXT_LINK_START_0__Today__TEXT_LINK_END_0__ meeting')
        payload=self.store.db.execute('SELECT encrypted_payload FROM secondary_outbox').fetchone()[0]
        self.assertNotIn(b'example.invalid',payload)
        self.store.db.execute('UPDATE secondary_outbox SET next_attempt_at=0');self.store.db.commit()
        engine=Outbox(self.store.db,key,app.LOGGER,reply_mode=True,allowed_chat=-100123,allowed_thread=(824,825,7))
        bot.send_message.side_effect=None
        bot.send_message.return_value=SimpleNamespace(message_id=999)
        with patch.object(app,'translate') as translate:
            await engine.tick(bot)
            translate.assert_not_called()
        self.assertEqual(bot.send_message.call_args.kwargs['entities'][0].url,'https://example.invalid/private')
        self.assertIsNone(self.store.db.execute('SELECT encrypted_payload FROM secondary_outbox').fetchone()[0])
