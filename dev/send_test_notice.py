"""Send one Korean notice from a test bot to a test group topic."""

import asyncio
import inspect
import os
from pathlib import Path

from telegram import Bot, MessageEntity


TEXT = "📢 테스트 공지\n\n오늘 오후 7시에 전체 회의가 있습니다."


async def main() -> None:
    token = os.environ.get("TEST_NOTICE_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TEST_NOTICE_BOT_TOKEN is required.")
    try:
        chat_id = int(os.environ["TEST_CHAT_ID"])
        thread_id = int(os.environ["TEST_THREAD_ID"])
    except (KeyError, ValueError) as exc:
        raise SystemExit("TEST_CHAT_ID and TEST_THREAD_ID must be numeric IDs.") from exc

    content = os.environ.get("TEST_NOTICE_TEXT", TEXT)
    media_type = os.environ.get("TEST_MEDIA_TYPE", "").lower()
    poll_type = os.environ.get("TEST_POLL_TYPE", "").lower()
    spoiler_text = os.environ.get("TEST_SPOILER_TEXT", "")
    if media_type not in ("", "photo", "video", "file"):
        raise SystemExit("TEST_MEDIA_TYPE must be photo, video, or file.")
    if poll_type not in ("", "poll", "quiz") or (poll_type and (media_type or spoiler_text)):
        raise SystemExit("TEST_POLL_TYPE must be poll or quiz, without media/spoiler.")
    if spoiler_text and (media_type or content.count(spoiler_text) != 1):
        raise SystemExit("TEST_SPOILER_TEXT must occur exactly once in a text notice.")
    entities = None
    if spoiler_text:
        start = content.index(spoiler_text)
        entities = [MessageEntity(
            MessageEntity.SPOILER,
            len(content[:start].encode("utf-16-le")) // 2,
            len(spoiler_text.encode("utf-16-le")) // 2,
        )]
    async with Bot(token) as bot:
        if poll_type:
            question, options = (("회의 참석이 가능하신가요?", ["참석합니다", "참석할 수 없습니다"])
                                 if poll_type == "poll" else
                                 ("회의는 언제 시작하나요?", ["오후 6시", "오후 7시", "오후 8시"]))
            quiz_args = {}
            if poll_type == "quiz":
                if "correct_option_ids" in inspect.signature(bot.send_poll).parameters:
                    quiz_args["correct_option_ids"] = [1]
                else:
                    quiz_args["correct_option_id"] = 1
            sent = await bot.send_poll(
                chat_id=chat_id, message_thread_id=thread_id,
                question=question, options=options,
                type="quiz" if poll_type == "quiz" else "regular",
                **quiz_args,
            )
        elif media_type:
            path = Path(os.environ.get("TEST_MEDIA_PATH", ""))
            if not path.is_file():
                raise SystemExit("TEST_MEDIA_PATH must point to an existing file.")
            kind = "document" if media_type == "file" else media_type
            with path.open("rb") as media:
                sent = await getattr(bot, f"send_{kind}")(
                    chat_id=chat_id, message_thread_id=thread_id,
                    caption=content or None, **{kind: media},
                )
        else:
            sent = await bot.send_message(
                chat_id=chat_id, message_thread_id=thread_id, text=content, entities=entities,
            )
    print(f"sent: chat_id={sent.chat_id} thread_id={sent.message_thread_id} message_id={sent.message_id}")


if __name__ == "__main__":
    asyncio.run(main())
