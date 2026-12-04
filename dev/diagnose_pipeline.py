"""DEV-only metadata diagnostics; production app.py and Forward flow stay unchanged."""
import argparse
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as worker
from telegram import Update

CURRENT_MESSAGE = ContextVar('diagnostic_message', default=None)
ORIGIN_TYPES = {'user', 'hidden_user', 'chat', 'channel'}
CONTENT_REASONS = {'caption_missing', 'unsupported_poll_type', 'invalid_poll_options',
                   'no_korean', 'poll_entity_present', 'unsupported_message_type',
                   'text_missing', 'unsupported_entity', 'custom_emoji_spoiler_combination',
                   'invalid_entity', 'duplicate'}
ENTITY_TYPES = {'text_link', 'text_mention', 'code', 'pre', 'email', 'cashtag', 'date_time'}


def source_reject_reason(message, cfg):
    """Mirror handle() in its exact predicate order; regression tests enforce parity."""
    if message is None:
        return 'not_message_update'
    if message.from_user is None:
        return 'from_user_missing'
    if message.chat.type not in ('group', 'supergroup'):
        return 'chat_type_not_group'
    if message.sender_chat is not None:
        return 'sender_chat_present'
    if message.chat_id != cfg['chat_id']:
        return 'chat_id_mismatch'
    if message.message_thread_id != cfg['thread_id']:
        return 'thread_id_mismatch'
    if not message.from_user.is_bot:
        return 'from_user_not_bot'
    if message.from_user.id != cfg['bot_id']:
        return 'from_user_id_mismatch'
    return None


def metadata(message):
    user = message.from_user if message else None
    username = user.username if user else None
    # Never allow log injection or arbitrary Telegram string fields into logs.
    username = username if isinstance(username, str) and re.fullmatch(r'[A-Za-z0-9_]{1,32}', username) else None
    origin = message.forward_origin if message else None
    origin_type = getattr(origin, 'type', None)
    return dict(message_id=message.message_id if message else None,
                chat_id=message.chat_id if message else None,
                thread_id=message.message_thread_id if message else None,
                from_user_id=user.id if user else None, from_username=username,
                sender_chat_present=bool(message and message.sender_chat is not None),
                forward_origin_type=origin_type if origin_type in ORIGIN_TYPES else 'unknown' if origin else None,
                has_text=bool(message and message.text is not None),
                has_caption=bool(message and message.caption is not None),
                media_group_id_present=bool(message and message.media_group_id is not None))


def content_reason(skipped):
    if skipped is None:
        return None
    reason = skipped.reason if skipped.reason in CONTENT_REASONS else 'unknown_content_rejection'
    if reason == 'unsupported_entity':
        reason += ':' + (skipped.entity_type if skipped.entity_type in ENTITY_TYPES else 'other')
    return reason


def event(message, stage, reason=None):
    return {**metadata(message), 'stage': stage,
            'decision': 'rejected' if reason else 'accepted', 'reject_reason': reason}


def emit(message, stage, reason=None):
    worker.LOGGER.info(json.dumps(event(message, stage, reason), ensure_ascii=True))


def inspect_update(update, cfg):
    """Read-only replay: no Store, Gemini, Telegram or polling calls."""
    message = update.message
    reason = source_reject_reason(message, cfg)
    rows = [event(message, 'source_filter', reason)]
    if reason is None:
        rows.append(event(message, 'content_extraction', content_reason(worker.message_skip_reason(message))))
    return rows


# Counts use Unicode code points; unavailable response counts are null, never guessed.
from collections import Counter
DIAGNOSTIC_STATE = ContextVar('diagnostic_state', default=None)
MARKERS = re.compile('|'.join(pattern.pattern for pattern in (
    worker.PLACEHOLDER, worker.PHONE_MARKER, worker.COMMAND_MARKER,
    worker.MENTION_MARKER, worker.HASHTAG_MARKER, worker.SPOILER_MARKER)))


def reason_event(stage, error_reason=None, missing=None):
    state = DIAGNOSTIC_STATE.get() or {}
    message = CURRENT_MESSAGE.get()
    return dict(message_id=message.message_id if message else None, stage=stage,
                error_reason=error_reason, input_length=state.get('input_length'),
                output_length=state.get('output_length'),
                placeholder_count=state.get('placeholder_count', 0),
                missing_placeholder_count=state.get('missing_placeholder_count') if missing is None else missing)


def reason_log(stage, error_reason=None, missing=None):
    worker.LOGGER.info(json.dumps(reason_event(stage, error_reason, missing)))


def expected_markers(name, values):
    if name == 'restore_spoilers':
        return [f'__SPOILER_{side}_{i}__' for i in range(values) for side in ('START', 'END')]
    if name == 'restore_hashtags':
        return [marker for i, value in enumerate(values) for marker in (
            (f'__HASHTAG_START_{i}__', f'__HASHTAG_END_{i}__') if worker.korean_hashtag(value)
            else (f'__HASHTAG_{i}__',))]
    prefix = {'restore_urls': 'URL', 'restore_phone_numbers': 'PHONE_NUMBER',
              'restore_bot_commands': 'BOT_COMMAND', 'restore_mentions': 'MENTION'}[name]
    return [f'__{prefix}_{i}__' for i in range(len(values))]


def install_worker_diagnostics():
    """DEV wrappers only. Preserve original validation, exceptions, retries and sends."""
    restore_names = ('restore_spoilers', 'restore_urls', 'restore_bot_commands',
                     'restore_phone_numbers', 'restore_mentions', 'restore_hashtags')
    names = ('handle', 'process_message', 'generate_once_more', 'send_once_more', 'mask_urls') + restore_names
    originals = {name: getattr(worker, name) for name in names}

    async def handle(update, context):
        message = update.message
        text = (message.text if message.text is not None else message.caption) if message else None
        token = CURRENT_MESSAGE.set(message)
        stats_token = DIAGNOSTIC_STATE.set(dict(input_length=len(text or ''), output_length=None, placeholder_count=0))
        try:
            return await originals['handle'](update, context)
        finally:
            DIAGNOSTIC_STATE.reset(stats_token)
            CURRENT_MESSAGE.reset(token)

    def mask_urls(*args, **kwargs):
        result = originals['mask_urls'](*args, **kwargs)
        state = DIAGNOSTIC_STATE.get()
        if state is not None:
            state['expected_markers'] = Counter(MARKERS.findall(result[0]))
            state['placeholder_count'] = sum(state['expected_markers'].values())
        return result

    async def generate(*args, **kwargs):
        reason_log('gemini_request_started')
        try:
            result = await originals['generate_once_more'](*args, **kwargs)
        except Exception as error:
            # Exact known literals are mapped internally, never output as exception strings.
            reason = 'gemini_request_failed'
            if isinstance(error, RuntimeError) and error.args == ('Gemini returned empty text',):
                reason = 'gemini_empty_response'
                if DIAGNOSTIC_STATE.get() is not None:
                    DIAGNOSTIC_STATE.get()['output_length'] = 0
            elif isinstance(error, RuntimeError) and error.args == ('Gemini did not return a complete translation',):
                reason = 'gemini_incomplete_response'
            reason_log('gemini_response_validation', reason)
            raise
        if DIAGNOSTIC_STATE.get() is not None:
            DIAGNOSTIC_STATE.get()['output_length'] = len(result)
            expected = DIAGNOSTIC_STATE.get().get('expected_markers', Counter())
            DIAGNOSTIC_STATE.get()['missing_placeholder_count'] = sum((expected - Counter(MARKERS.findall(result))).values())
        return result

    def protect_restore(name):
        pattern = {'restore_spoilers': worker.SPOILER_MARKER, 'restore_urls': worker.PLACEHOLDER,
                   'restore_bot_commands': worker.COMMAND_MARKER, 'restore_phone_numbers': worker.PHONE_MARKER,
                   'restore_mentions': worker.MENTION_MARKER, 'restore_hashtags': worker.HASHTAG_MARKER}[name]
        def wrapped(text, values):
            expected = Counter(expected_markers(name, values))
            actual = Counter(pattern.findall(text))
            missing = sum((expected - actual).values())
            duplicate = any(actual[marker] > count for marker, count in expected.items())
            try:
                return originals[name](text, values)
            except Exception:
                # Original exception still decides failure; diagnostics never accept bad output.
                reason = 'placeholder_missing' if missing else 'placeholder_duplicate' if duplicate else 'placeholder_restore_failed'
                state = DIAGNOSTIC_STATE.get() or {}
                reason_log(name, reason, state.get('missing_placeholder_count', missing))
                raise
        return wrapped

    async def send(message, *args, **kwargs):
        reason_log('telegram_send_started')
        try:
            return await originals['send_once_more'](message, *args, **kwargs)
        except Exception:
            reason_log('telegram_send', 'telegram_send_failed')
            raise

    async def process(message, cfg):
        result = await originals['process_message'](message, cfg)
        # Read status only; never change replay suppression or mutate the Store here.
        if result is None:
            row = cfg['store'].db.execute('select status from messages where chat_id=? and source_message_id=?',
                                          (message.chat_id, message.message_id)).fetchone()
            if row and row[0] == 'sent':
                reason_log('success', missing=0)
        return result

    worker.handle, worker.process_message = handle, process
    worker.mask_urls, worker.generate_once_more, worker.send_once_more = mask_urls, generate, send
    for name in restore_names:
        setattr(worker, name, protect_restore(name))

    def uninstall():
        for name, original in originals.items():
            setattr(worker, name, original)
    return uninstall


def synthetic_caption():
    # All names, links and contact details are synthetic.
    text = ('[수신-테스트]\\nhttps://example.invalid/notice/123\\n'
            '프로젝트 워크숍 안내입니다.\\n1. 참석 신청서를 등록해주세요.\\n'
            '준비물: 노트, 펜, 이름표\\n'
            '2. 일정 7월16일, 시간 9시~10시20분 / 16시까지 등록\\n'
            '3. 장소: 가상 회의실 2층\\n4. 문의: 010-0000-0000\\n'
            '5. 대상: 참가자 12명, 진행자 3명, 7월 신청자\\n'
            + ('안내: 신청 대상자는 정해진 순서에 따라 좌석과 자료를 확인해주세요. '
               '이전에 신청한 경우에도 이번 달 신청 여부를 다시 확인합니다.\\n' * 7))
    text = text.replace('\\n', '\n')
    phone = '010-0000-0000'
    offset = len(text[:text.index(phone)].encode('utf-16-le')) // 2
    entities = (worker.MessageEntity(worker.MessageEntity.PHONE_NUMBER, offset, len(phone)),)
    return text, entities


def reproduce(mode='intact', api_key=None):
    """No Store/polling/Telegram send. All inputs synthetic, outputs never printed."""
    text, entities = synthetic_caption()
    message_token = CURRENT_MESSAGE.set(type('SyntheticMessage', (), {'message_id': -7505})())
    stats_token = DIAGNOSTIC_STATE.set(dict(input_length=len(text), output_length=None, placeholder_count=0))
    uninstall = install_worker_diagnostics()
    try:
        source, entities, commands = worker.mask_bot_commands(text, entities)
        source, entities, phones = worker.mask_phone_numbers(source, entities)
        source, entities, mentions = worker.mask_mentions(source, entities)
        source, entities, hashtags = worker.mask_hashtags(source, entities)
        marked, spoilers = worker.mask_spoilers(source, entities)
        masked, urls = worker.mask_urls(marked, () if spoilers else entities)
        reason_log('gemini_request_started')
        if api_key:
            try:
                translated = worker.translate(masked, api_key)
            except Exception as error:
                reason = 'gemini_empty_response' if error.args == ('Gemini returned empty text',) else (
                    'gemini_incomplete_response' if error.args == ('Gemini did not return a complete translation',) else 'gemini_request_failed')
                if reason == 'gemini_empty_response': DIAGNOSTIC_STATE.get()['output_length'] = 0
                reason_log('gemini_response_validation', reason)
                return False
        else:
            translated = masked
            if mode == 'missing_url': translated = translated.replace('__URL_0__', '', 1)
            if mode == 'missing_phone': translated = translated.replace('__PHONE_NUMBER_0__', '', 1)
            if mode == 'duplicate_url': translated += '__URL_0__'
            if mode == 'duplicate_phone': translated += '__PHONE_NUMBER_0__'
        DIAGNOSTIC_STATE.get()['output_length'] = len(translated)
        expected = DIAGNOSTIC_STATE.get().get('expected_markers', Counter())
        DIAGNOSTIC_STATE.get()['missing_placeholder_count'] = sum((expected - Counter(MARKERS.findall(translated))).values())
        try:
            worker.restore_spoilers(worker.restore_bot_commands(worker.restore_phone_numbers(
                worker.restore_mentions(worker.restore_urls(worker.restore_hashtags(translated, hashtags), urls), mentions), phones), commands), spoilers)
        except Exception:
            return False
        reason_log('reproduction_completed', missing=0)
        return True
    finally:
        uninstall()
        DIAGNOSTIC_STATE.reset(stats_token)
        CURRENT_MESSAGE.reset(message_token)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--inspect', nargs='+', metavar='LOCAL_UPDATE_JSON')
    mode.add_argument('--run-worker', action='store_true')
    mode.add_argument('--reproduce', choices=('intact','missing_url','missing_phone','duplicate_url','duplicate_phone','live'))
    args = parser.parse_args()
    if args.reproduce:
        worker.configure_logging('INFO')
        key = os.environ['GEMINI_API_KEY'] if args.reproduce == 'live' else None
        if not reproduce(args.reproduce, key):
            raise SystemExit(2)
        return
    if args.run_worker:
        if os.environ.get('PIPELINE_DIAGNOSTICS_ENABLED') != 'true':
            raise ValueError('Diagnostics disabled')
        install_worker_diagnostics()
        worker.main()
        return
    cfg = dict(chat_id=int(os.environ['TARGET_CHAT_ID']), thread_id=int(os.environ['TARGET_THREAD_ID']),
               bot_id=int(os.environ['TARGET_BOT_ID']))
    for filename in args.inspect:
        update = Update.de_json(json.loads(Path(filename).read_text(encoding='utf-8')), None)
        for row in inspect_update(update, cfg):
            print(json.dumps(row, ensure_ascii=True))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Never print payloads, exception strings, paths, tokens or provider responses.
        print('diagnostic_failure', file=sys.stderr)
        raise SystemExit(1) from None
