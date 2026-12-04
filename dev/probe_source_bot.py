"""Bot API observer; receipt depends on server privacy/Bot-to-Bot settings.

For one-shot user-account author discovery use probe_source_bot_mtproto.py.
No payload output, storage, translation or replies.
"""
import logging
import os

from telegram.ext import Application, MessageHandler, filters

CHAT_ID = -1009000000001
THREAD_ID = 7111
SOURCE_BOT_USERNAME = "demo_noticebot"
LOGGER = logging.getLogger('source_identity_probe')


def matches_source_username(username):
    # Temporary discovery identifier; replace with a numeric sender-ID allowlist later.
    return isinstance(username, str) and username.strip().lstrip('@').lower() == SOURCE_BOT_USERNAME


def configure_logging():
    logging.captureWarnings(True)
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(logging.NullHandler())
    for name in logging.root.manager.loggerDict:
        if name != LOGGER.name:
            logging.getLogger(name).disabled = True
    LOGGER.handlers.clear()
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(message)s'))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    LOGGER.disabled = False


async def observe(update, context):
    message = update.message
    if (message is None or message.chat_id != CHAT_ID
            or message.message_thread_id != THREAD_ID):
        return
    user = message.from_user
    if user is None or not matches_source_username(user.username):
        return
    # Only explicit numeric/boolean fields: never stringify Telegram objects.
    user_id = str(int(user.id)) if user is not None else 'None'
    is_bot = str(bool(user.is_bot)) if user is not None else 'None'
    LOGGER.info(
        'message_id=%d chat_id=%d message_thread_id=%d '
        'from_user.id=%s from_user.is_bot=%s sender_chat_present=%s',
        int(message.message_id), int(message.chat_id), int(message.message_thread_id),
        user_id, is_bot, str(message.sender_chat is not None),
    )


async def on_error(update, context):
    # Exceptions may contain request URLs/tokens or payloads. Never print them.
    return


def main():
    configure_logging()
    try:
        token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
        if not token:
            raise ValueError('Missing token')
        application = Application.builder().token(token).concurrent_updates(False).build()
        application.add_handler(MessageHandler(filters.ALL, observe))
        application.add_error_handler(on_error)
        application.run_polling(allowed_updates=['message'], drop_pending_updates=False)
    except Exception:
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
