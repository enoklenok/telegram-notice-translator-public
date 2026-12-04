"""One-shot user-account MTProto identity probe. Memory session; no payload files."""
import asyncio
from getpass import getpass
import logging
import os
import warnings

from telethon import TelegramClient, events, types
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import MemorySession

CHAT_ID = -1009000000001
THREAD_ID = 7111
SOURCE_BOT_USERNAME = "demo_noticebot"
TIMEOUT = 600
LOGGER = logging.getLogger('source_identity_mtproto')


def matches_source_username(username):
    # Temporary discovery identifier; replace with a numeric sender-ID allowlist later.
    return isinstance(username, str) and username.strip().lstrip('@').lower() == SOURCE_BOT_USERNAME


def configure_logging():
    # Telethon exception strings may contain input. Only our six-field output is allowed.
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(logging.NullHandler())
    for name in logging.root.manager.loggerDict:
        if name != LOGGER.name:
            logging.getLogger(name).disabled = True
    warnings.filterwarnings('ignore')
    LOGGER.handlers.clear()
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(message)s'))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    LOGGER.disabled = False


def topic_id(message):
    header = message.reply_to
    if header is None or not header.forum_topic:
        return None
    return header.reply_to_top_id or header.reply_to_msg_id


async def observe(event):
    """Return true only for a verified bot author; never use forward/via_bot identity."""
    if event.chat_id != CHAT_ID:
        return False
    message = event.message
    if topic_id(message) != THREAD_ID:
        return False
    peer = message.from_id
    if not isinstance(peer, types.PeerUser):
        return False
    sender = await event.get_sender()
    if (not isinstance(sender, types.User) or sender.id != peer.user_id
            or not matches_source_username(sender.username)):
        return False
    sender_chat = False
    user_id, is_bot = int(sender.id), bool(sender.bot)
    LOGGER.info(
        'message_id=%d chat_id=%d message_thread_id=%d '
        'from_user.id=%s from_user.is_bot=%s sender_chat_present=%s',
        int(message.id), int(event.chat_id), THREAD_ID,
        str(user_id), str(is_bot), str(sender_chat),
    )
    return is_bot is True and not sender_chat


async def login(client):
    # Explicit sign-in avoids Telethon.start() printing the account display name.
    phone = getpass('Telegram user phone (hidden): ')
    await client.send_code_request(phone)
    code = getpass('Telegram login code (hidden): ')
    try:
        user = await client.sign_in(phone=phone, code=code)
    except SessionPasswordNeededError:
        user = await client.sign_in(password=getpass('Telegram 2FA password (hidden): '))
    if not isinstance(user, types.User) or user.bot:
        raise ValueError('User account required')


async def run_probe(api_id, api_hash):
    client = TelegramClient(MemorySession(), api_id, api_hash, catch_up=False,
                            sequential_updates=True)
    done = asyncio.Event()
    failed = False
    client.loop.set_exception_handler(lambda loop, context: None)
    try:
        await client.connect()
        await login(client)
        target = None
        # Resolve the existing membership/access hash without fetching chat history.
        # Dialog previews received internally are never inspected, printed or stored.
        async for dialog in client.iter_dialogs():
            if dialog.id == CHAT_ID:
                target = dialog.input_entity
                break
        if target is None:
            raise ValueError('User must already belong to the target group')

        async def on_message(event):
            nonlocal failed
            try:
                if await observe(event):
                    done.set()
            except Exception:
                failed = True
                done.set()

        client.add_event_handler(on_message, events.NewMessage(chats=[target]))
        # Wait for NEW messages only; no history or catch-up replay.
        await asyncio.wait_for(done.wait(), timeout=TIMEOUT)
        if failed:
            raise RuntimeError('Probe failed')
    finally:
        # Revoke the temporary login when possible, and always disconnect.
        try:
            if client.is_connected() and await client.is_user_authorized():
                await client.log_out()
        finally:
            await client.disconnect()


def main():
    configure_logging()
    try:
        api_id = int(os.environ['TELEGRAM_API_ID'])
        api_hash = os.environ['TELEGRAM_API_HASH'].strip()
        if api_id <= 0 or not api_hash:
            raise ValueError('Invalid API credentials')
        asyncio.run(run_probe(api_id, api_hash))
    except KeyboardInterrupt:
        pass
    except Exception:
        # No token, phone, username, payload, URL, exception text or traceback output.
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
