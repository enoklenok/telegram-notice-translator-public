"""Translate Korean text and media captions from one bot in one topic."""

import asyncio
from contextvars import ContextVar
from typing import NamedTuple
from collections import Counter, deque
from pathlib import Path
import sqlite3
import tempfile
import time
import json
import logging
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from telegram import Message, MessageEntity, Update
from telegram.error import BadRequest, NetworkError, RetryAfter
from rich_message import (rich_content, extract as extract_rich, ContentView, RichFailure,
                          TABLE_MARKER, SEGMENT_SCHEMA, TableSegments, check_table_entity_boundaries,
                          validate_tables, render_tables)
import httpx
from telegram.ext import Application, ContextTypes, MessageHandler, filters


PROMPT = """Translate the following Korean Telegram announcement into natural, grammatically correct English.
Preserve the original meaning. Do not add or remove information.
Do not infer or add information that is not explicitly present in the source.
Do not convert calendar systems or years unless the source itself provides the conversion.
Do not add parenthetical explanations or inferred equivalents.
Do not expand organization-specific terms, titles, abbreviations, dates, or names based on outside knowledge.
When a term is ambiguous or organization-specific, translate conservatively rather than guessing.
Preserve numbers, dates, names, and factual qualifiers exactly unless linguistic reordering is required.
For example, 프로젝트 43년 may be rendered as Project Year 43; never append an inferred year such as (2023).
Preserve names, dates, times, numbers, emoji, links, and line breaks accurately.
Do not assume the type of organization unless it is clear from the original text.
Keep URL placeholders such as __URL_0__ unchanged and in the same order.
Keep bot command placeholders such as __BOT_COMMAND_0__ unchanged and in the same order.
Keep phone placeholders such as __PHONE_NUMBER_0__ unchanged and in the same order.
Keep mention placeholders such as __MENTION_0__ unchanged and in the same order.
Keep hashtag placeholders such as __HASHTAG_0__ unchanged and in the same order.
Inside __HASHTAG_START_n__ and __HASHTAG_END_n__, translate the Korean hashtag
into one English hashtag: keep #, use only English letters/digits/underscores,
no spaces, preferably natural PascalCase (e.g. #주간회의 -> #WeeklyMeeting,
#카드뉴스 -> #CardNews). Preserve every marker, hashtag count and order.
Never add hashtags outside these markers. Do not translate English or numeric placeholders.
Keep __SPOILER_START_n__ and __SPOILER_END_n__ markers unchanged, around the translated hidden words.
Keep __TEXT_LINK_START_n__ and __TEXT_LINK_END_n__ unchanged, in order, around the translated link label. Never insert a URL for these labels.
Keep the tone suitable for an announcement. Use simple, natural English.
Check articles (a/an/the), verb agreement, and tense before responding.
Do not explain the translation. Output only the translated text."""
MODEL = "gemini-3.5-flash-lite"
URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
PLACEHOLDER = re.compile(r"__URL_\d+__")
HASHTAG_MARKER = re.compile(r"__HASHTAG_(?:(?:START|END)_)?\d+__")
MENTION_MARKER = re.compile(r"__MENTION_\d+__")
PHONE_MARKER = re.compile(r"__PHONE_NUMBER_\d+__")
COMMAND_MARKER = re.compile(r"__BOT_COMMAND_\d+__")
TEXT_LINK_MARKER = re.compile(r"__TEXT_LINK_(?:START|END)_\d+__")
SPOILER_MARKER = re.compile(r"__SPOILER_(?:START|END)_\d+__")
NOTICE_HEADER_IDS = (
    "9000000000000000001", "9000000000000000002", "9000000000000000003",
    "9000000000000000004", "9000000000000000005", "9000000000000000006",
)
CUSTOM_EMOJI_KEYS = {
    "9000000000000000007": "mark_1",
    "9000000000000000008": "mark_2",
}


PREPARATION_CONTEXT = ContextVar("preparation_diagnostics", default=None)
PREPARATION_OPERATIONS = frozenset({"bot_command", "phone_number", "mention", "hashtag",
                                    "custom_emoji", "spoiler", "url", "final_input"})
PREPARATION_PHASES = frozenset({"entity_collection", "entity_range_offset_conversion",
    "placeholder_generation", "protected_entity_replacement", "hashtag_preparation",
    "custom_emoji_handling", "final_input_validation"})


def preparation_phase(phase):
    state = PREPARATION_CONTEXT.get()
    if state is not None:
        state["phase"] = phase if phase in PREPARATION_PHASES else "unknown"


def preparation_operation(operation):
    state = PREPARATION_CONTEXT.get()
    if state is not None:
        state["operation"] = operation if operation in PREPARATION_OPERATIONS else "unknown"
        state["phase"] = "entity_collection"


def preparation_placeholders(count):
    state = PREPARATION_CONTEXT.get()
    if state is not None:
        state["placeholder_count"] += count


def replace_custom_emojis(text: str, entities: tuple[MessageEntity, ...], labels: dict | None = None) -> str:
    labels = labels or {}
    items = sorted((entity for entity in entities if entity.type == MessageEntity.CUSTOM_EMOJI),
                   key=lambda entity: entity.offset)
    preparation_phase("entity_range_offset_conversion")
    encoded = text.encode("utf-16-le")
    parts, position, index = [], 0, 0
    while index < len(items):
        preparation_phase("entity_range_offset_conversion")
        entity = items[index]
        start = entity.offset * 2
        if start < position or entity.length <= 0 or (entity.offset + entity.length) * 2 > len(encoded):
            raise ValueError("Invalid custom emoji position")
        parts.append(encoded[position:start].decode("utf-16-le"))
        preparation_phase("custom_emoji_handling")
        group = items[index:index + len(NOTICE_HEADER_IDS)]
        if (tuple(item.custom_emoji_id for item in group) == NOTICE_HEADER_IDS
                and all(group[j].offset + group[j].length == group[j + 1].offset
                        for j in range(len(group) - 1))):
            if "header_1" not in labels:
                raise ValueError("Missing private label")
            parts.append(labels["header_1"])
            position = (group[-1].offset + group[-1].length) * 2
            index += len(group)
        else:
            key = CUSTOM_EMOJI_KEYS.get(entity.custom_emoji_id)
            if key and key not in labels:
                raise ValueError("Missing private label")
            parts.append(labels.get(key, ""))
            position = (entity.offset + entity.length) * 2
            index += 1
    parts.append(encoded[position:].decode("utf-16-le"))
    return "".join(parts)


def mask_text_links(text, entities):
    if "__TEXT_LINK" in text:
        raise ValueError("Reserved link marker")
    raw = text.encode("utf-16-le")
    links = sorted((e for e in entities if e.type == MessageEntity.TEXT_LINK), key=lambda e: e.offset)
    edits, urls = [], []
    previous = 0
    for i, entity in enumerate(links):
        start, end = entity.offset, entity.offset + entity.length
        if start < previous or end <= start or end * 2 > len(raw) or not entity.url:
            raise ValueError("Invalid link span")
        raw[:start * 2].decode("utf-16-le")
        raw[:end * 2].decode("utf-16-le")
        edits.extend(((start, f"__TEXT_LINK_START_{i}__"), (end, f"__TEXT_LINK_END_{i}__")))
        urls.append(entity.url)
        previous = end
    # Insert markers at UTF-16 boundaries; all other entities retain their own spans.
    output, position = [], 0
    for offset, marker in edits:
        output.extend((raw[position * 2:offset * 2].decode("utf-16-le"), marker))
        position = offset
    output.append(raw[position * 2:].decode("utf-16-le"))
    adjusted = []
    for entity in entities:
        if entity.type == MessageEntity.TEXT_LINK:
            continue
        start, end = entity.offset, entity.offset + entity.length
        left = start + sum(len(marker) for offset, marker in edits if offset <= start)
        right = end + sum(len(marker) for offset, marker in edits if offset < end)
        adjusted.append(MessageEntity(entity.type, left, right-left,
                                      custom_emoji_id=entity.custom_emoji_id))
    return "".join(output), tuple(adjusted), urls


def restore_text_links(text, urls, entities):
    expected = [marker for i in range(len(urls)) for marker in
                (f"__TEXT_LINK_START_{i}__", f"__TEXT_LINK_END_{i}__")]
    matches = list(TEXT_LINK_MARKER.finditer(text))
    if [m.group() for m in matches] != expected:
        raise RuntimeError("Link marker validation failed")
    stripped = TEXT_LINK_MARKER.sub("", text)
    if "__TEXT_LINK" in stripped:
        raise RuntimeError("Malformed link marker")
    def units(value):
        return len(value.encode("utf-16-le")) // 2
    def remap(offset):
        return offset - sum(units(m.group()) for m in matches if units(text[:m.end()]) <= offset)
    restored = [MessageEntity(e.type, remap(e.offset), remap(e.offset+e.length)-remap(e.offset))
                for e in entities]
    for i in range(len(urls)):
        begin, finish = matches[2*i:2*i+2]
        label = text[begin.end():finish.start()]
        if not label.strip():
            raise RuntimeError("Empty link label")
        left = remap(units(text[:begin.end()]))
        restored.append(MessageEntity(MessageEntity.TEXT_LINK, left, units(label), url=urls[i]))
    return stripped, restored


def mask_spoilers(text: str, entities: tuple[MessageEntity, ...]) -> tuple[str, int]:
    preparation_phase("placeholder_generation")
    if SPOILER_MARKER.search(text):
        raise ValueError("Source text contains a reserved spoiler marker")
    preparation_phase("entity_range_offset_conversion")
    spans = []
    encoded = text.encode("utf-16-le")
    for entity in entities:
        if entity.type == MessageEntity.SPOILER:
            start = len(encoded[:entity.offset * 2].decode("utf-16-le"))
            end = len(encoded[:(entity.offset + entity.length) * 2].decode("utf-16-le"))
            spans.append((start, end))
    spans.sort()
    if any(start >= end or (i and start < spans[i - 1][1])
           for i, (start, end) in enumerate(spans)):
        raise ValueError("Overlapping or empty spoiler")
    pieces, position = [], 0
    for i, (start, end) in enumerate(spans):
        preparation_phase("placeholder_generation")
        preparation_placeholders(2)
        pieces.extend((text[position:start], f"__SPOILER_START_{i}__",
                       text[start:end], f"__SPOILER_END_{i}__"))
        position = end
    pieces.append(text[position:])
    return "".join(pieces), len(spans)


def restore_spoilers(text: str, count: int) -> tuple[str, list[MessageEntity]]:
    expected = [marker for i in range(count)
                for marker in (f"__SPOILER_START_{i}__", f"__SPOILER_END_{i}__")]
    if SPOILER_MARKER.findall(text) != expected:
        raise RuntimeError("Gemini changed or reordered spoiler markers")
    parts = SPOILER_MARKER.split(text)
    if any(not parts[i].strip() for i in range(1, len(parts), 2)):
        raise RuntimeError("Gemini returned an empty spoiler")
    output = ""
    restored = []
    for index, part in enumerate(parts):
        if index % 2:
            offset = len(output.encode("utf-16-le")) // 2
            length = len(part.encode("utf-16-le")) // 2
            restored.append(MessageEntity(MessageEntity.SPOILER, offset, length))
        output += part
    return output, restored


def mask_urls(text: str, entities: tuple[MessageEntity, ...], *, table_boundaries=False) -> tuple[str, list[str]]:
    preparation_phase("placeholder_generation")
    if PLACEHOLDER.search(text):
        raise ValueError("Source text contains a reserved URL placeholder")
    preparation_phase("entity_range_offset_conversion")
    encoded = text.encode("utf-16-le")
    spans = [
        (len(encoded[:e.offset * 2].decode("utf-16-le")),
         len(encoded[:(e.offset + e.length) * 2].decode("utf-16-le")))
        for e in entities if e.type == MessageEntity.URL
    ]
    for match in URL.finditer(text):
        left, right = match.span()
        if table_boundaries:
            boundary = TABLE_MARKER.search(text, left, right)
            if boundary is not None:
                right = boundary.start()
        if not any(left < end and start < right for start, end in spans):
            spans.append((left, right))
    spans.sort()
    urls = [text[start:end] for start, end in spans]
    pieces, position = [], 0
    for index, (start, end) in enumerate(spans):
        preparation_phase("placeholder_generation")
        preparation_placeholders(1)
        pieces.extend((text[position:start], f"__URL_{index}__"))
        position = end
    pieces.append(text[position:])
    return "".join(pieces), urls


def restore_urls(text: str, urls: list[str]) -> str:
    expected = [f"__URL_{i}__" for i in range(len(urls))]
    if PLACEHOLDER.findall(text) != expected:
        raise RuntimeError("Gemini changed or omitted a URL placeholder")
    return PLACEHOLDER.sub(lambda match: urls[int(match.group()[6:-2])], text)


def mask_literal_entities(text, entities, entity_type, marker_pattern, prefix, render=None):
    """Mask UTF-16 literal spans and remap remaining protection entities."""
    preparation_phase("placeholder_generation")
    if marker_pattern.search(text):
        raise ValueError("Source contains a reserved literal marker")
    preparation_phase("entity_collection")
    commands = sorted((e for e in entities if e.type == entity_type),
                      key=lambda e: e.offset)
    if not commands:
        return text, entities, []
    raw = text.encode("utf-16-le")
    edits, values, parts, position = [], [], [], 0
    for index, command in enumerate(commands):
        preparation_phase("entity_range_offset_conversion")
        start, end = command.offset, command.offset + command.length
        if start < position or command.length <= 0 or end * 2 > len(raw):
            raise ValueError("Invalid literal span")
        value = raw[start * 2:end * 2].decode("utf-16-le")
        preparation_phase("hashtag_preparation" if render else "placeholder_generation")
        marker = render(index, value) if render else f"{prefix}{index}__"
        preparation_placeholders(2 if marker.startswith("__HASHTAG_START_") else 1)
        parts.extend((raw[position * 2:start * 2].decode("utf-16-le"), marker))
        values.append(raw[start * 2:end * 2].decode("utf-16-le"))
        edits.append((start, end, len(marker.encode("utf-16-le")) // 2 - command.length))
        position = end
    parts.append(raw[position * 2:].decode("utf-16-le"))

    def remap(offset):
        if any(start < offset < end for start, end, _ in edits):
            raise ValueError("Entity boundary inside literal")
        return offset + sum(delta for _, end, delta in edits if end <= offset)

    preparation_phase("protected_entity_replacement")
    adjusted = []
    for entity in entities:
        if entity.type == entity_type or entity.type not in (
                MessageEntity.URL, MessageEntity.SPOILER, MessageEntity.CUSTOM_EMOJI,
                MessageEntity.BOT_COMMAND, MessageEntity.PHONE_NUMBER, MessageEntity.MENTION, MessageEntity.HASHTAG):
            continue
        start, end = entity.offset, entity.offset + entity.length
        if entity.type != MessageEntity.SPOILER and any(
                start < right and left < end for left, right, _ in edits):
            raise ValueError("Overlapping protection entities")
        preparation_phase("entity_range_offset_conversion")
        left, right = remap(start), remap(end)
        preparation_phase("protected_entity_replacement")
        adjusted.append(MessageEntity(entity.type, left, right - left,
                                       custom_emoji_id=entity.custom_emoji_id))
    for match in URL.finditer(text):
        left = len(text[:match.start()].encode("utf-16-le")) // 2
        right = len(text[:match.end()].encode("utf-16-le")) // 2
        if any(left < end and start < right for start, end, _ in edits):
            raise ValueError("Literal overlaps URL")
    return "".join(parts), tuple(adjusted), values


def mask_bot_commands(text, entities):
    return mask_literal_entities(text, entities, MessageEntity.BOT_COMMAND,
                                 COMMAND_MARKER, "__BOT_COMMAND_")


def mask_phone_numbers(text, entities):
    return mask_literal_entities(text, entities, MessageEntity.PHONE_NUMBER,
                                 PHONE_MARKER, "__PHONE_NUMBER_")


def mask_mentions(text, entities):
    return mask_literal_entities(text, entities, MessageEntity.MENTION,
                                 MENTION_MARKER, "__MENTION_")


def korean_hashtag(value):
    return bool(re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", value))


def translatable_hashtag(value):
    return "@" not in value and korean_hashtag(value)


def mask_hashtags(text, entities):
    def render(index, value):
        if translatable_hashtag(value):
            return f"__HASHTAG_START_{index}__{value}__HASHTAG_END_{index}__"
        return f"__HASHTAG_{index}__"
    return mask_literal_entities(text, entities, MessageEntity.HASHTAG,
                                 HASHTAG_MARKER, "__HASHTAG_", render=render)


class HashtagFailure(RuntimeError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def restore_hashtags(text, hashtags):
    expected = []
    for index, value in enumerate(hashtags):
        expected.extend((f"__HASHTAG_START_{index}__", f"__HASHTAG_END_{index}__")
                        if translatable_hashtag(value) else (f"__HASHTAG_{index}__",))
    observed = HASHTAG_MARKER.findall(text)
    if observed != expected:
        extra = set(observed) - set(expected)
        if extra:
            raise HashtagFailure("hashtag_marker_unexpected")
        counts, wanted = Counter(observed), Counter(expected)
        if counts - wanted:
            raise HashtagFailure("hashtag_marker_duplicate")
        if wanted - counts:
            raise HashtagFailure("hashtag_marker_missing")
        raise HashtagFailure("hashtag_marker_order")
    # Check the rest of the response before restoring protected URL fragments.
    residual = text
    replacements = []
    for index, value in enumerate(hashtags):
        if not translatable_hashtag(value):
            continue
        pattern = re.compile(rf"__HASHTAG_START_{index}__(.*?)__HASHTAG_END_{index}__", re.DOTALL)
        match = pattern.search(text)
        label = match.group(1)
        if DIAGNOSTIC_MARKERS.search(label) or "__HASHTAG" in label:
            raise HashtagFailure("hashtag_invalid_format")
        if re.fullmatch(r"#[A-Za-z0-9_]+", label) and re.search(r"[A-Za-z]", label):
            replacement = label
        elif re.fullmatch(r"#\w+(?:@[A-Za-z0-9_]+)?", label.strip()):
            # A single isolated tag can be replaced without deleting surrounding prose.
            replacement = value
        else:
            raise HashtagFailure("hashtag_invalid_format")
        replacements.append((match.start(), match.end(), replacement))
        residual = pattern.sub("", residual, count=1)
    if "__HASHTAG" in HASHTAG_MARKER.sub("", residual):
        raise HashtagFailure("hashtag_marker_malformed")
    if hashtags and re.search(r"#\w+", residual):
        raise HashtagFailure("hashtag_extra_outside")
    for start, end, replacement in reversed(replacements):
        text = text[:start] + replacement + text[end:]
    return re.sub(r"__HASHTAG_(\d+)__", lambda m: hashtags[int(m.group(1))], text)


def restore_mentions(text, mentions):
    if MENTION_MARKER.findall(text) != [f"__MENTION_{i}__" for i in range(len(mentions))]:
        raise RuntimeError("Gemini changed or reordered mention markers")
    return MENTION_MARKER.sub(lambda match: mentions[int(match.group()[10:-2])], text)


def restore_phone_numbers(text, phones):
    if PHONE_MARKER.findall(text) != [f"__PHONE_NUMBER_{i}__" for i in range(len(phones))]:
        raise RuntimeError("Gemini changed or reordered phone markers")
    return PHONE_MARKER.sub(lambda match: phones[int(match.group()[15:-2])], text)


def restore_bot_commands(text, commands):
    if COMMAND_MARKER.findall(text) != [f"__BOT_COMMAND_{i}__" for i in range(len(commands))]:
        raise RuntimeError("Gemini changed or reordered command markers")
    return COMMAND_MARKER.sub(lambda match: commands[int(match.group()[14:-2])], text)


class IncompleteTranslation(RuntimeError):
    pass


def translate(text: str, api_key: str, prompt: str = PROMPT, json_mode: bool = False,
              *, response_schema=None) -> str:
    body = {
        "systemInstruction": {"parts": [{"text": prompt}]},
        "contents": [{"role": "user", "parts": [{"text": text}]}],
        "generationConfig": {"temperature": 0.2, **({"responseMimeType": "application/json"} if json_mode else {})},
    }
    if response_schema is not None:
        body["generationConfig"].update(responseMimeType="application/json", responseJsonSchema=response_schema)
    request = Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            data = json.load(response)
    except HTTPError as exc:
        raise ApiFailure(exc.code) from None
    except (URLError, TimeoutError) as exc:
        raise ApiFailure() from None
    candidates = data.get("candidates", [])
    if not candidates or candidates[0].get("finishReason") != "STOP":
        raise IncompleteTranslation("Gemini did not return a complete translation")
    result = "".join(p.get("text", "") for p in candidates[0].get("content", {}).get("parts", []))
    if not result.strip():
        raise IncompleteTranslation("Gemini returned empty text")
    return result.strip()


def translate_poll(question: str, options: list[str], api_key: str, is_quiz: bool) -> str:
    prompt = ("Translate the Korean poll question and answer choices into natural, accurate English. "
              "Preserve each choice's position. Do not add or remove choices. "
              "Return only a JSON object with keys question (string) and options (array of strings).")
    if is_quiz:
        prompt += " Do not solve the quiz or reveal or infer the correct answer."
    source = json.dumps({"question": question, "options": options}, ensure_ascii=False)
    result = json.loads(translate(source, api_key, prompt, json_mode=True))
    if (not isinstance(result, dict) or set(result) != {"question", "options"}
            or not isinstance(result["question"], str) or not result["question"].strip()
            or not isinstance(result["options"], list) or len(result["options"]) != len(options)
            or any(not isinstance(option, str) or not option.strip() for option in result["options"])):
        raise RuntimeError("Gemini returned an invalid poll translation")
    return "\n".join([result["question"], *(f"{i}. {option}" for i, option in enumerate(result["options"], 1))])


class ApiFailure(Exception):
    def __init__(self, status=None):
        self.status = status


LOGGER = logging.getLogger("notice_worker")


def log_status(status, source_id=None, translated_id=None, failure=None, retry=None):
    # Only fixed field names and sanitized metadata can reach the production log.
    fields = [f"status={status}"]
    if source_id is not None:
        fields.append(f"source_message_id={int(source_id)}")
    if translated_id is not None:
        fields.append(f"translated_message_id={int(translated_id)}")
    if failure is not None:
        fields.append(f"failure_type={type(failure).__name__}")
        if isinstance(failure, ApiFailure) and failure.status is not None:
            fields.append(f"http_status={int(failure.status)}")
    if retry is not None:
        fields.append(f"retry={int(retry)}")
    LOGGER.log(logging.ERROR if failure else logging.INFO, " ".join(fields))


# Diagnostic-only token scans. Original restore functions remain the validation authority.
RESTORE_PATTERNS = {
    "restore_urls": PLACEHOLDER, "restore_phone_numbers": PHONE_MARKER,
    "restore_bot_commands": COMMAND_MARKER, "restore_mentions": MENTION_MARKER,
    "restore_rich_table": TABLE_MARKER, "restore_text_links": TEXT_LINK_MARKER, "restore_hashtags": HASHTAG_MARKER, "restore_spoilers": SPOILER_MARKER,
}
DIAGNOSTIC_MARKERS = re.compile("|".join(pattern.pattern for pattern in RESTORE_PATTERNS.values()))


def log_preparation_failure(message, error, state):
    """Log only type vocabulary/counts from original entities, never values or error text."""
    text_entities = message.entities or ()
    caption_entities = message.caption_entities or ()
    entities = text_entities if message.text is not None else caption_entities
    counts = Counter(e.type if e.type in DIAGNOSTIC_ENTITY_TYPES else "unknown" for e in entities)
    operation = state.get("operation")
    phase = state.get("phase")
    substage = (operation + "." + phase if operation in PREPARATION_OPERATIONS
                and phase in PREPARATION_PHASES else "unknown")
    exception_class = type(error).__name__
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", exception_class):
        exception_class = "unknown"
    LOGGER.error(json.dumps(dict(source_message_id=int(message.message_id), stage="preparation",
        preparation_substage=substage, exception_class=exception_class,
        entity_types=sorted(counts), entity_count=len(entities),
        text_entity_count=len(text_entities), caption_entity_count=len(caption_entities),
        placeholder_count=int(state.get("placeholder_count", 0)),
        custom_emoji_count=counts[MessageEntity.CUSTOM_EMOJI], hashtag_count=counts[MessageEntity.HASHTAG],
        url_entity_count=counts[MessageEntity.URL], spoiler_count=counts[MessageEntity.SPOILER])))


def log_pipeline_failure(message_id, stage, error, input_length, output_length, expected, observed):
    """Only fixed reason codes and counts; never serialize error/input/output values."""
    missing = None if observed is None else sum((expected - observed).values())
    if isinstance(error, HashtagFailure):
        reason = error.reason
    elif stage == "gemini_request":
        reason = "gemini_request_failed"
        if isinstance(error, RuntimeError) and error.args == ("Gemini returned empty text",):
            reason, output_length = "gemini_empty_response", 0
        elif isinstance(error, RuntimeError) and error.args == ("Gemini did not return a complete translation",):
            reason = "gemini_incomplete_response"
    elif stage in RESTORE_PATTERNS:
        pattern = RESTORE_PATTERNS[stage]
        relevant = {marker: count for marker, count in expected.items() if pattern.fullmatch(marker)}
        reason = "placeholder_restore_failed"
        if observed is not None:
            if any(observed[marker] < count for marker, count in relevant.items()):
                reason = "placeholder_missing"
            elif any(observed[marker] > count for marker, count in relevant.items()):
                reason = "placeholder_duplicate"
    else:
        reason = {"telegram_send": "telegram_send_failed", "preparation": "preparation_failed",
                  "reply_preparation": "reply_preparation_failed",
                  "delivery_recording": "delivery_recording_failed"}[stage]
    LOGGER.error(json.dumps({
        "message_id": int(message_id), "stage": stage, "error_reason": reason,
        "input_length": input_length, "output_length": output_length,
        "placeholder_count": sum(expected.values()), "missing_placeholder_count": missing,
    }))


def configure_logging(level):
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ValueError("Invalid log level")
    # Suppress dependency messages, tracebacks, HTTP URLs and exception strings.
    logging.captureWarnings(True)
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(logging.NullHandler())
    for name in logging.root.manager.loggerDict:
        if name != LOGGER.name:
            logging.getLogger(name).disabled = True
    LOGGER.handlers.clear()
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(level)
    LOGGER.propagate = False
    LOGGER.disabled = False


class Store:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        os.chmod(path, 0o600)
        self.db.execute("""CREATE TABLE IF NOT EXISTS messages (
            chat_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
            translated_message_id INTEGER, status TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (chat_id, source_message_id))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            chat_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
            destination TEXT NOT NULL, destination_chat_id INTEGER NOT NULL,
            destination_thread_id INTEGER NOT NULL, part INTEGER NOT NULL,
            status TEXT NOT NULL, translated_message_id INTEGER,
            PRIMARY KEY(chat_id, source_message_id, destination, destination_chat_id, destination_thread_id, part))""")
        self.db.execute("UPDATE deliveries SET status='uncertain' WHERE status IN ('sending','retrying')")
        # Never resend an ambiguous delivery after a crash. No source text is stored.
        self.db.execute("UPDATE messages SET status='uncertain' WHERE status='sending'")
        self.db.execute("UPDATE messages SET status='failed' WHERE status='processing'")
        self.db.commit()
        self.has_outbox = bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='secondary_outbox'").fetchone())
        if self.has_outbox:
            self.db.execute("PRAGMA secure_delete=ON")
            from secondary_outbox import expire_payloads
            expire_payloads(self.db, LOGGER)

    def contains(self, chat_id, source_id):
        return self.db.execute("SELECT 1 FROM messages WHERE chat_id=? AND source_message_id=?",
                               (chat_id, source_id)).fetchone() is not None

    def claim(self, chat_id, source_id):
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO messages(chat_id, source_message_id, status) VALUES (?, ?, 'processing')",
            (chat_id, source_id))
        self.db.commit()
        return cursor.rowcount == 1

    def finish(self, chat_id, source_id, status, translated_id=None):
        self.db.execute("""UPDATE messages SET status=?,
            translated_message_id=COALESCE(?, translated_message_id)
            WHERE chat_id=? AND source_message_id=?""", (status, translated_id, chat_id, source_id))
        self.db.commit()

    def delivery(self, source_chat, source_id, destination, chat, thread, part, status, message_id=None):
        self.db.execute("""INSERT INTO deliveries VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO UPDATE SET status=excluded.status,
            translated_message_id=COALESCE(excluded.translated_message_id, deliveries.translated_message_id)""",
            (source_chat, source_id, destination, chat, thread or 0, part, status, message_id))
        self.db.commit()

    def claim_delivery(self, source_chat, source_id, chat, thread, part):
        cursor = self.db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?, 'secondary', ?, ?, ?, 'sending', NULL)",
                                 (source_chat, source_id, chat, thread or 0, part))
        self.db.commit()
        return cursor.rowcount == 1

    def close(self):
        self.db.close()


class RateLimit:
    def __init__(self):
        self.recent = deque()

    def allow(self):
        now = time.monotonic()
        while self.recent and self.recent[0] <= now - 60:
            self.recent.popleft()
        if len(self.recent) >= 30:
            return False
        self.recent.append(now)
        return True


def load_labels(path):
    if not path:
        return {}
    labels = json.loads(Path(path).read_text(encoding="utf-8"))
    if (not isinstance(labels, dict) or set(labels) - {"header_1", "mark_1", "mark_2"}
            or any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in labels.values())
            or any(PLACEHOLDER.search(v) or SPOILER_MARKER.search(v) or COMMAND_MARKER.search(v) or PHONE_MARKER.search(v) or MENTION_MARKER.search(v) or HASHTAG_MARKER.search(v) for v in labels.values())):
        raise ValueError("Invalid private config")
    return labels


def split_reply(text, entities, limit=4096):
    """Prefer paragraph boundaries; preserve all characters and UTF-16 spoiler spans."""
    output, start, units = [], 0, 0
    while start < len(text):
        end, size = start, 0
        while end < len(text):
            width = 2 if ord(text[end]) > 0xFFFF else 1
            if size + width > limit:
                break
            size += width
            end += 1
        if end < len(text):
            boundary = text.rfind("\n\n", start, end)
            if boundary >= start:
                end = boundary + 2
            else:
                boundary = text.rfind("\n", start, end)
                if boundary >= start:
                    end = boundary + 1
        for match in URL.finditer(text):
            if match.start() < end < match.end():
                if match.start() <= start:
                    raise ValueError("URL exceeds reply limit")
                end = match.start()
                break
        part = text[start:end]
        if not part.strip():
            raise ValueError("Empty reply part")
        length = len(part.encode("utf-16-le")) // 2
        spans = []
        for entity in entities:
            left = max(units, entity.offset)
            right = min(units + length, entity.offset + entity.length)
            if left < right:
                spans.append(MessageEntity(entity.type, left - units, right - left, url=entity.url))
        output.append((part, spans))
        start, units = end, units + length
    return output


async def generate_once_more(call, source_id):
    for attempt in range(2):
        try:
            return await asyncio.to_thread(call)
        except ApiFailure as exc:
            transient = exc.status is None or exc.status == 429 or exc.status >= 500
            if attempt or not transient:
                raise
            log_status("retry", source_id, failure=exc, retry=1)
            await asyncio.sleep(2)


async def send_once_more(message, text, entities):
    for attempt in range(2):
        try:
            return await message.reply_text(text, entities=entities or None,
                                            do_quote=True, disable_web_page_preview=True)
        except (RetryAfter, NetworkError) as exc:
            # Timeouts may already have delivered the reply; do not blindly duplicate it.
            safe = isinstance(exc, RetryAfter) or isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout))
            if attempt or not safe:
                raise
            delay = exc.retry_after if isinstance(exc, RetryAfter) else 2
            if hasattr(delay, "total_seconds"):
                delay = delay.total_seconds()
            log_status("retry", message.message_id, failure=exc, retry=1)
            await asyncio.sleep(float(delay) + 0.1)


DIAGNOSTIC_REASONS = frozenset({
    "chat_type_mismatch", "sender_chat_present", "chat_mismatch", "thread_mismatch",
    "from_user_missing", "sender_not_bot", "sender_id_mismatch",
    "no_translatable_content", "unsupported_entity", "unsupported_message_type",
    "invalid_rich_message", "unsupported_poll_type", "invalid_poll_options", "poll_entity_present", "no_korean",
    "custom_emoji_spoiler_combination", "invalid_entity", "duplicate", "rate_limited",
    "placeholder_validation_failure", "gemini_api_failure", "preparation_failure",
    "telegram_send_failure", "delivery_recording_failure", "reply_preparation_failure",
})
DIAGNOSTIC_ENTITY_TYPES = frozenset(str(value) for value in MessageEntity.ALL_TYPES)
DIAGNOSTIC_STAGES = frozenset({"source_validation", "content_validation", "dedupe", "rate_limit",
    "preparation", "gemini_request", "reply_preparation", "telegram_send", "delivery_recording",
    *RESTORE_PATTERNS})


def log_production_diagnostic(message, cfg, status, stage, reason=None, entity_type=None):
    """Explicit allowlists only; never serialize messages, exceptions or sender values."""
    fields = [f"status={status if status in ('skipped', 'failed', 'sent') else 'unknown'}",
              f"source_message_id={int(message.message_id)}",
              f"stage={stage if stage in DIAGNOSTIC_STAGES else 'unknown'}"]
    if reason is not None:
        fields.append(f"skip_reason={reason if reason in DIAGNOSTIC_REASONS else 'unknown'}")
    if entity_type is not None:
        fields.append(f"entity_type={entity_type if entity_type in DIAGNOSTIC_ENTITY_TYPES else 'unknown'}")
    user = message.from_user
    media_type = next((name for name in ('photo', 'video', 'document', 'animation', 'audio', 'voice', 'sticker', 'poll')
                       if getattr(message, name, None)), 'none')
    metadata = dict(chat_match=message.chat_id == cfg['chat_id'],
                    thread_match=message.message_thread_id == cfg['thread_id'],
                    sender_is_bot=bool(user and user.is_bot), sender_chat_present=message.sender_chat is not None,
                    sender_id_match=bool(user and user.id == cfg['bot_id']),
                    has_text=bool(message.text), has_caption=bool(message.caption))
    fields.extend(f"{name}={str(value).lower()}" for name, value in metadata.items())
    fields.append(f"media_type={media_type}")
    LOGGER.info(" ".join(fields))


def log_scoped_source_identity(message, cfg):
    """Discovery metadata only, restricted to the configured production chat/topic."""
    if (message.chat_id != cfg['chat_id'] or message.message_thread_id != cfg['thread_id']
            or message.from_user is None):
        return
    user = message.from_user
    LOGGER.info(
        "source_message_id=%d from_user.id=%d from_user.is_bot=%s sender_chat_present=%s",
        int(message.message_id), int(user.id), str(bool(user.is_bot)).lower(),
        str(message.sender_chat is not None).lower(),
    )


def log_message_field_diagnostic(message):
    """Shape only: never serialize a Message, nested value, or unknown field value."""
    required = frozenset({"checklist", "poll", "photo", "document", "video", "animation",
                          "story", "video_note", "paid_media", "forum_topic_created"})
    # Installed SDK field names are trusted schema, including service-message fields.
    known = {name for name in Message.__slots__ if not name.startswith('_')}
    for name in sorted(known | required):
        value = getattr(message, name, None)
        present = value is not None and (bool(value) if isinstance(value, (bool, tuple, list)) else True)
        if name not in required and not present:
            continue
        fields = [f"source_message_id={int(message.message_id)}", f"message_field={name}",
                  f"present={str(present).lower()}"]
        if isinstance(value, (tuple, list)):
            fields.append(f"count={len(value)}")
        if name == "checklist":
            tasks = getattr(value, "tasks", ()) if value is not None else ()
            fields.append(f"task_count={len(tasks) if isinstance(tasks, (tuple, list)) else 0}")
        LOGGER.info(" ".join(fields))
    # New Bot API fields unknown to this SDK: report bounded field names only.
    # Do not descend into api_kwargs or log its scalar/nested values.
    unknown = getattr(message, "api_kwargs", None) or {}
    rejected = 0
    for name in unknown:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
            rejected += 1
            continue
        LOGGER.info("source_message_id=%d message_field=%s present=true",
                    int(message.message_id), name)
    if rejected:
        LOGGER.info("source_message_id=%d unknown_field_count=%d", int(message.message_id), rejected)


def production_source_skip_reason(message, cfg):
    # Preserve the previous gate's short-circuit order and acceptance conditions.
    if not message.from_user:
        return "from_user_missing"
    if message.chat.type not in ("group", "supergroup"):
        return "chat_type_mismatch"
    if message.sender_chat is not None:
        return "sender_chat_present"
    if message.chat_id != cfg['chat_id']:
        return "chat_mismatch"
    if message.message_thread_id != cfg['thread_id']:
        return "thread_mismatch"
    if not message.from_user.is_bot:
        return "sender_not_bot"
    if message.from_user.id != cfg['bot_id']:
        return "sender_id_mismatch"
    return None


async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message:
        return
    cfg = context.application.bot_data
    log_scoped_source_identity(message, cfg)
    reason = production_source_skip_reason(message, cfg)
    if reason is not None:
        log_production_diagnostic(message, cfg, "skipped", "source_validation", reason)
        return
    skipped = await process_message(message, dict(cfg, production_skip_diagnostics=True))
    if isinstance(skipped, SkipReason):
        reason = ("no_translatable_content" if skipped.reason in ('caption_missing', 'text_missing')
                  else skipped.reason)
        log_production_diagnostic(message, cfg, "skipped",
                                  "dedupe" if reason == 'duplicate' else "content_validation",
                                  reason, skipped.entity_type)
        if reason == "unsupported_message_type":
            log_message_field_diagnostic(message)


def forward_message_allowed(message, cfg):
    """Independent human-forward source gate shared with the standalone DEV runner."""
    return bool(cfg.get("forward_test_mode") is True and message and message.from_user
                and message.chat.type in ("group", "supergroup")
                and message.sender_chat is None and not message.from_user.is_bot
                and message.chat_id == cfg["test_chat_id"]
                and message.message_thread_id == cfg["test_thread_id"]
                and message.from_user.id == cfg["test_user_id"]
                and message.forward_origin is not None)


FORWARD_SKIP_REASONS = frozenset({
    "invalid_rich_message", "unsupported_poll_type", "invalid_poll_options", "no_korean", "poll_entity_present",
    "unsupported_message_type", "caption_missing", "text_missing", "unsupported_entity",
    "custom_emoji_spoiler_combination", "invalid_entity", "duplicate",
})
FORWARD_ENTITY_TYPES = frozenset(str(value) for value in MessageEntity.ALL_TYPES)


def log_forward_skip(source_id, skipped):
    reason = skipped.reason if skipped.reason in FORWARD_SKIP_REASONS else "unknown"
    fields = f"status=dev_skipped source_message_id={int(source_id)} reason={reason}"
    if reason == "unsupported_entity":
        entity_type = skipped.entity_type if skipped.entity_type in FORWARD_ENTITY_TYPES else "unknown"
        fields += f" entity_type={entity_type}"
    LOGGER.info(fields)


def user_translation_allowed(message, cfg):
    return bool(message and message.from_user and message.chat.type in ("group", "supergroup")
                and message.sender_chat is None and not message.from_user.is_bot
                and message.chat_id == cfg["chat_id"] and message.message_thread_id in cfg.get("thread_ids", (cfg["thread_id"],))
                and (message.from_user.id == cfg["sender_id"]
                     or (message.message_thread_id, message.from_user.id)
                     in cfg.get("additional_senders", ())))


async def route_update(update, context):
    """One dispatcher, one poller; disjoint chats and explicit per-route state."""
    cfg = context.application.bot_data
    test_cfg = cfg.get("forward_test")
    message = update.message
    user_cfg = cfg.get("user_translation")
    if user_cfg is not None and message and message.chat_id == user_cfg["chat_id"]:
        if user_translation_allowed(message, user_cfg):
            skipped = await process_message(message, dict(user_cfg, reply_bot=context.bot))
            if isinstance(skipped, SkipReason):
                log_forward_skip(message.message_id, skipped)
        return
    if test_cfg is not None and message and message.chat_id == test_cfg["test_chat_id"]:
        if forward_message_allowed(message, test_cfg):
            skipped = await process_message(message, test_cfg)
            if isinstance(skipped, SkipReason):
                log_forward_skip(message.message_id, skipped)
        return
    await handle(update, context)


def load_forward_config(production_chat_id):
    enabled = os.environ.get("ENABLE_FORWARD_TEST", "0")
    if enabled not in ("0", "1"):
        raise ValueError("Invalid forward test flag")
    if enabled == "0":
        return None
    cfg = dict(forward_test_mode=True, test_chat_id=int(os.environ["TEST_CHAT_ID"]),
               test_thread_id=int(os.environ["TEST_THREAD_ID"]),
               test_user_id=int(os.environ["TEST_USER_ID"]))
    if (cfg["test_chat_id"] >= 0 or cfg["test_chat_id"] == production_chat_id
            or cfg["test_thread_id"] <= 0 or cfg["test_user_id"] <= 0):
        raise ValueError("Invalid isolated test route config")
    return cfg


def open_forward_store(path, production_path):
    path, production_path = Path(path), Path(production_path)
    if (path.is_symlink() or path.resolve() == production_path.resolve()
            or (path.exists() and production_path.exists() and path.samefile(production_path))):
        raise ValueError("Unsafe shared test ledger")
    return Store(path)


class SkipReason(NamedTuple):
    reason: str
    entity_type: str | None = None


def message_skip_reason(message) -> SkipReason | None:
    """Shared content gate; return metadata only, without logging or side effects."""
    poll = message.poll
    if (poll is None and message.text is None and (message.photo or message.video or message.document or message.animation)
            and not (message.caption or "").strip()):
        return SkipReason("caption_missing")
    if poll is not None:
        if poll.type not in ("regular", "quiz"):
            return SkipReason("unsupported_poll_type")
        question, options = poll.question, [option.text for option in poll.options]
        if len(options) < 2 or not all(options):
            return SkipReason("invalid_poll_options")
        if not re.search(r"[가-힣]", question + "".join(options)):
            return SkipReason("no_korean")
        if poll.question_entities or any(option.text_entities for option in poll.options):
            return SkipReason("poll_entity_present")
        source, entities = None, ()
    elif message.text is not None:
        source, entities = message.text, message.entities or ()
    elif (message.photo or message.video or message.document) and not message.animation:
        source, entities = message.caption, message.caption_entities or ()
    else:
        return SkipReason("unsupported_message_type")
    if poll is None:
        if not source:
            return SkipReason("caption_missing" if message.text is None else "text_missing")
        if not re.search(r"[가-힣]", source):
            return SkipReason("no_korean")
        for entity in entities:
            # Formatting is accepted as plain text; protection entities stay intact.
            if entity.type not in (MessageEntity.URL, MessageEntity.TEXT_LINK, MessageEntity.SPOILER, MessageEntity.CUSTOM_EMOJI,
                                   MessageEntity.BOLD, MessageEntity.ITALIC,
                                   MessageEntity.UNDERLINE, MessageEntity.STRIKETHROUGH, MessageEntity.BOT_COMMAND,
                                   MessageEntity.PHONE_NUMBER, MessageEntity.MENTION, MessageEntity.HASHTAG, MessageEntity.BLOCKQUOTE,
                                   MessageEntity.EXPANDABLE_BLOCKQUOTE):
                return SkipReason("unsupported_entity", entity.type)
        if (any(e.type == MessageEntity.CUSTOM_EMOJI for e in entities)
                and any(e.type == MessageEntity.SPOILER for e in entities)):
            return SkipReason("custom_emoji_spoiler_combination")

    if source is not None:
        raw = source.encode("utf-16-le")
        try:
            for entity in entities:
                if entity.offset < 0 or entity.length <= 0 or (entity.offset + entity.length) * 2 > len(raw):
                    return SkipReason("invalid_entity")
                raw[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le")
        except UnicodeDecodeError:
            return SkipReason("invalid_entity")
    return None



def log_rich_failure(source_id, stage, failure):
    LOGGER.info("source_message_id=%d stage=%s skip_reason=invalid_rich_message "
                "rich_category=%s rich_type=%s rich_path=%s rich_reason=%s",
                int(source_id), stage, failure.category, failure.kind, failure.path, failure.reason)


async def process_message(message, cfg) -> SkipReason | None:
    """Shared pipeline. Callers must authenticate the source before calling."""
    coordinates = []
    rich = rich_content(message)
    if rich is not None:
        try:
            if message.text is not None or message.caption is not None or message.poll is not None:
                raise RichFailure()
            text, rich_entities = extract_rich(rich, coordinates=coordinates)
            message = ContentView(message, text, rich_entities)
        except RichFailure as exc:
            log_rich_failure(message.message_id, "content_validation", exc)
            return SkipReason("invalid_rich_message")
        except (RecursionError, UnicodeError, TypeError):
            log_rich_failure(message.message_id, "content_validation", RichFailure())
            return SkipReason("invalid_rich_message")
    skipped = message_skip_reason(message)
    if skipped is not None:
        return skipped
    poll = message.poll
    if poll is not None:
        question, options = poll.question, [option.text for option in poll.options]
        source, entities = None, ()
    elif message.text is not None:
        source, entities = message.text, message.entities or ()
    else:
        source, entities = message.caption, message.caption_entities or ()
    store, source_id = cfg["store"], message.message_id
    if store.contains(message.chat_id, source_id):
        return SkipReason("duplicate")
    if not cfg["rate_limit"].allow():
        if store.claim(message.chat_id, source_id):
            store.finish(message.chat_id, source_id, "rate_limited")
        log_status("rate_limited", source_id)
        if cfg.get("production_skip_diagnostics") is True:
            log_production_diagnostic(message, cfg, "skipped", "rate_limit", "rate_limited")
        return
    if not store.claim(message.chat_id, source_id):
        return SkipReason("duplicate")
    log_status("processing", source_id)
    stage, sent_id = "processing", None
    diagnostic_stage = "preparation"
    input_length = len(source) if source is not None else len(question) + sum(map(len, options))
    output_length, expected, observed = None, Counter(), None
    preparation_state = {"operation": "final_input", "phase": "entity_collection", "placeholder_count": 0}
    preparation_token = PREPARATION_CONTEXT.set(preparation_state)
    try:
        # Only the new message text/caption is processed; media and nested replies are untouched.
        if poll is not None:
            diagnostic_stage = "gemini_request"
            english = await generate_once_more(
                lambda: translate_poll(question, options, cfg["api_key"], poll.type == "quiz"), source_id)
            output_length, observed = len(english), Counter()
            spoiler_entities = []
        else:
            preparation_operation("text_link")
            if coordinates:
                check_table_entity_boundaries(source, entities)
            source, entities, text_links = mask_text_links(source, entities)
            preparation_operation("bot_command")
            source, entities, commands = mask_bot_commands(source, entities)
            preparation_operation("phone_number")
            source, entities, phones = mask_phone_numbers(source, entities)
            preparation_operation("mention")
            source, entities, mentions = mask_mentions(source, entities)
            preparation_operation("hashtag")
            source, entities, hashtags = mask_hashtags(source, entities)
            preparation_operation("custom_emoji")
            has_custom = any(e.type == MessageEntity.CUSTOM_EMOJI for e in entities)
            cleaned = replace_custom_emojis(source, entities, cfg["labels"]) if has_custom else source
            preparation_operation("spoiler")
            marked, count = mask_spoilers(cleaned, () if has_custom else entities)
            preparation_operation("url")
            url_entities = () if count or has_custom else entities
            masked, urls = (mask_urls(marked, url_entities, table_boundaries=True) if coordinates
                            else mask_urls(marked, url_entities))
            preparation_operation("final_input")
            preparation_phase("final_input_validation")
            expected = Counter(DIAGNOSTIC_MARKERS.findall(masked))
            prompt = PROMPT
            segments = TableSegments(masked, coordinates, DIAGNOSTIC_MARKERS) if coordinates else None
            if segments is not None:
                prompt += (
                    "\nThe input is a JSON array of segments with integer id and text. "
                    "Return a JSON array with exactly one {id, text} object for each input ID. "
                    "Translate each text in place. Keep every protected marker in its original segment "
                    "and preserve the digits and numeric separators. Do not add table boundaries."
                )
            request_text = segments.request_json() if segments is not None else masked
            requests = 0

            def request_translation(current_prompt):
                nonlocal requests
                requests += 1
                if segments is not None:
                    return translate(request_text, cfg["api_key"], prompt=current_prompt,
                                     json_mode=True, response_schema=SEGMENT_SCHEMA)
                if current_prompt == PROMPT:
                    return translate(request_text, cfg["api_key"])
                return translate(request_text, cfg["api_key"], prompt=current_prompt)

            for validation_attempt in range(2):
                diagnostic_stage = "gemini_request"
                output_length, observed = None, None
                try:
                    try:
                        if validation_attempt == 0:
                            translated = await generate_once_more(lambda: request_translation(prompt), source_id)
                        else:
                            translated = await asyncio.to_thread(
                                request_translation, prompt + "\nCheck every ID if the output is JSON. "
                                "Keep each protected marker once, in source order. If unsure how to translate a "
                                "hashtag, keep the original single hashtag inside its original boundaries."
                            )
                    except IncompleteTranslation:
                        if segments is None:
                            raise
                        diagnostic_stage = "restore_rich_table"
                        raise RichFailure("segment_response_incomplete", "blocks", "table", "translation") from None
                    output_length = len(translated)
                    if segments is not None:
                        diagnostic_stage = "restore_rich_table"
                        translated = segments.reassemble(translated)
                    observed = Counter(DIAGNOSTIC_MARKERS.findall(translated))
                    if coordinates:
                        diagnostic_stage = "restore_rich_table"
                        validate_tables(masked, translated, coordinates, DIAGNOSTIC_MARKERS)
                    diagnostic_stage = "restore_hashtags"
                    english = restore_hashtags(translated, hashtags)
                except (HashtagFailure, RichFailure) as exc:
                    if requests >= 2:
                        raise
                    if isinstance(exc, RichFailure):
                        log_rich_failure(source_id, diagnostic_stage, exc)
                    log_pipeline_failure(source_id, diagnostic_stage, exc, input_length,
                                         output_length, expected, observed)
                    LOGGER.info("status=validation_retry source_message_id=%d stage=%s", source_id, diagnostic_stage)
                else:
                    break
            diagnostic_stage = "restore_urls"
            english = restore_urls(english, urls)
            diagnostic_stage = "restore_mentions"
            english = restore_mentions(english, mentions)
            diagnostic_stage = "restore_phone_numbers"
            english = restore_phone_numbers(english, phones)
            diagnostic_stage = "restore_bot_commands"
            english = restore_bot_commands(english, commands)
            diagnostic_stage = "restore_spoilers"
            english, spoiler_entities = restore_spoilers(english, count)
            diagnostic_stage = "restore_text_links"
            english, spoiler_entities = restore_text_links(english, text_links, spoiler_entities)
            if coordinates:
                diagnostic_stage = "restore_rich_table"
                english, spoiler_entities = render_tables(english, spoiler_entities, coordinates)
            if DIAGNOSTIC_MARKERS.search(english):
                diagnostic_stage = "reply_preparation"
                raise RuntimeError("Unrestored marker")
        diagnostic_stage = "reply_preparation"
        parts = split_reply(english, spoiler_entities)
        if cfg.get("user_reply_outbox") is not None:
            diagnostic_stage = "delivery_recording"
            cfg["user_reply_outbox"].enqueue(message.chat_id, source_id, message.chat_id,
                                           message.message_thread_id, parts)
            await cfg["user_reply_outbox"].tick(cfg["reply_bot"])
            return
        for part_index, (part, spans) in enumerate(parts):
            stage = "sending"
            diagnostic_stage = "delivery_recording"
            store.finish(message.chat_id, source_id, stage)
            diagnostic_stage = "telegram_send"
            sent = await send_once_more(message, part, spans)
            diagnostic_stage = "delivery_recording"
            sent_id = sent.message_id
            store.finish(message.chat_id, source_id, "partial", sent_id)
            log_status("part_sent", source_id, sent_id)
        diagnostic_stage = "delivery_recording"
        store.finish(message.chat_id, source_id, "sent", sent_id)
        log_status("sent", source_id, sent_id)
        if cfg.get("production_skip_diagnostics") is True:
            log_production_diagnostic(message, cfg, "sent", "telegram_send")
    except Exception as exc:
        if isinstance(exc, RichFailure):
            log_rich_failure(source_id, diagnostic_stage, exc)
        status = "uncertain" if stage == "sending" and isinstance(exc, NetworkError) and not isinstance(exc, BadRequest) else "partial" if sent_id else "failed"
        store.finish(message.chat_id, source_id, status, sent_id)
        if cfg.get("production_skip_diagnostics") is True:
            reason = ("placeholder_validation_failure" if diagnostic_stage in RESTORE_PATTERNS else
                      {"gemini_request": "gemini_api_failure", "telegram_send": "telegram_send_failure",
                       "delivery_recording": "delivery_recording_failure",
                       "reply_preparation": "reply_preparation_failure"}.get(diagnostic_stage, "preparation_failure"))
            log_production_diagnostic(message, cfg, "failed", diagnostic_stage, reason)
        if diagnostic_stage == "preparation":
            log_preparation_failure(message, exc, preparation_state)
        log_pipeline_failure(source_id, diagnostic_stage, exc, input_length, output_length, expected, observed)
    finally:
        PREPARATION_CONTEXT.reset(preparation_token)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log_status("polling_failure", failure=context.error)


async def close_store(application):
    application.bot_data["store"].close()
    if application.bot_data.get("user_translation"):
        application.bot_data["user_translation"]["store"].close()
    if application.bot_data.get("forward_test") is not None:
        application.bot_data["forward_test"]["store"].close()


class PreflightFailure(Exception):
    """Reason is always an internal fixed code, never a configuration value."""
    def __init__(self, reason):
        self.reason = reason


def preflight_integer(name, positive=True):
    try:
        value = int(os.environ[name])
    except (KeyError, ValueError):
        raise PreflightFailure("invalid_" + name.lower()) from None
    if (value <= 0 if positive else value >= 0):
        raise PreflightFailure("invalid_" + name.lower())
    return value


def preflight_labels():
    filename = os.environ.get("PRIVATE_LABELS_FILE", "").strip()
    if not filename:
        raise PreflightFailure("private_labels_file_missing")
    path = Path(filename)
    try:
        if not path.is_file():
            raise PreflightFailure("private_labels_file_missing")
        if not os.access(path, os.R_OK):
            raise PreflightFailure("private_labels_file_unreadable")
        labels = load_labels(path)
    except PermissionError:
        raise PreflightFailure("private_labels_file_unreadable") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise PreflightFailure("private_labels_invalid_json") from None
    except ValueError:
        raise PreflightFailure("private_labels_invalid_config") from None
    except OSError:
        raise PreflightFailure("private_labels_file_unreadable") from None
    if set(labels) != {"header_1", "mark_1", "mark_2"}:
        raise PreflightFailure("private_labels_invalid_config")
    return labels


def preflight_data_directory(path="data"):
    try:
        directory = Path(path)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not directory.is_dir() or not os.access(directory, os.W_OK | os.X_OK):
            raise PreflightFailure("data_directory_not_writable")
        # Startup-only write probe; closed/deleted immediately, no payload or ledger access.
        with tempfile.TemporaryFile(dir=directory):
            pass
    except OSError:
        raise PreflightFailure("data_directory_not_writable") from None


def preflight_forward_config(chat_id):
    try:
        return load_forward_config(chat_id)
    except KeyError:
        raise PreflightFailure("forward_test_config_missing") from None
    except ValueError:
        raise PreflightFailure("forward_test_config_invalid") from None


def preflight_user_translation(production_chat, test_cfg):
    flag = os.environ.get("ENABLE_USER_TRANSLATION_ROUTE", "0")
    if flag not in ("0", "1"):
        raise PreflightFailure("invalid_user_translation_flag")
    if flag == "0":
        return None
    chat = preflight_integer("USER_TRANSLATION_CHAT_ID", positive=False)
    if "USER_TRANSLATION_THREAD_IDS" in os.environ:
        try:
            parts = os.environ["USER_TRANSLATION_THREAD_IDS"].split(",")
            if not all(re.fullmatch(r"[0-9]+", part.strip()) for part in parts):
                raise ValueError
            threads = tuple(dict.fromkeys(int(part.strip()) for part in parts))
            if not threads or any(thread <= 0 for thread in threads):
                raise ValueError
        except ValueError:
            raise PreflightFailure("invalid_user_translation_thread_ids") from None
        thread = threads[0]
    else:
        thread = preflight_integer("USER_TRANSLATION_THREAD_ID")
        threads = (thread,)
    sender = preflight_integer("USER_TRANSLATION_SENDER_ID")
    additional_senders = set()
    additional = os.environ.get("USER_TRANSLATION_ADDITIONAL_SENDERS", "").strip()
    if additional:
        try:
            for entry in additional.split(","):
                match = re.fullmatch(r"([0-9]+)\s*:\s*([0-9]+)", entry.strip())
                if not match:
                    raise ValueError
                topic_id, user_id = map(int, match.groups())
                if topic_id not in threads or user_id <= 0:
                    raise ValueError
                additional_senders.add((topic_id, user_id))
        except ValueError:
            raise PreflightFailure("invalid_user_translation_additional_senders") from None
    if chat == production_chat or (test_cfg and chat == test_cfg["test_chat_id"]):
        raise PreflightFailure("user_translation_route_overlap")
    from cryptography.fernet import Fernet
    key = os.environ.get("USER_TRANSLATION_OUTBOX_KEY", "").strip()
    try:
        Fernet(key.encode("ascii"))
    except (ValueError, TypeError, UnicodeError):
        raise PreflightFailure("invalid_user_translation_outbox_key") from None
    return dict(chat_id=chat, thread_id=thread, thread_ids=threads, sender_id=sender,
                additional_senders=frozenset(additional_senders), key=key)


def open_user_store():
    path = Path("data/user_translation.sqlite3")
    for other in (Path("data/messages.sqlite3"), Path("data/forward_test.sqlite3")):
        if path.is_symlink() or path.resolve() == other.resolve() or (path.exists() and other.exists() and path.samefile(other)):
            raise PreflightFailure("unsafe_user_translation_ledger")
    return Store(path)


def preflight_admin_alert():
    flag = os.environ.get("ENABLE_ADMIN_ALERT", "0")
    if flag not in ("0", "1"):
        raise PreflightFailure("invalid_admin_alert_flag")
    if flag == "0":
        return None
    try:
        chat = int(os.environ["ADMIN_ALERT_CHAT_ID"])
        if chat == 0:
            raise ValueError()
    except (KeyError, ValueError):
        raise PreflightFailure("invalid_admin_alert_chat_id") from None
    thread = preflight_integer("ADMIN_ALERT_THREAD_ID") if os.environ.get("ADMIN_ALERT_THREAD_ID", "").strip() else None
    return dict(chat_id=chat, thread_id=thread)


async def start_outbox(application):
    settings = application.bot_data.get("user_translation")
    if settings:
        application.bot_data["outbox_task"] = asyncio.create_task(settings["user_reply_outbox"].run(application.bot))
    if application.bot_data.get("outbox_retention"):
        from secondary_outbox import retention_only
        application.bot_data["legacy_alert_task"] = asyncio.create_task(retention_only(application.bot_data["store"].db, LOGGER, application.bot, application.bot_data.get("admin_alert")))


async def stop_outbox(application):
    for name in ("outbox_task", "legacy_alert_task"):
        task = application.bot_data.pop(name, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def main() -> None:
    # systemd EnvironmentFile or an exported environment supplies secrets; no dotenv parser needed.
    os.umask(0o077)
    try:
        configure_logging(os.environ.get("LOG_LEVEL", "INFO").strip() or "INFO")
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not token:
            raise PreflightFailure("telegram_bot_token_missing")
        if not api_key:
            raise PreflightFailure("gemini_api_key_missing")
        chat_id = preflight_integer("TARGET_CHAT_ID", positive=False)
        thread_id = preflight_integer("TARGET_THREAD_ID")
        bot_id = preflight_integer("TARGET_BOT_ID")
        admin_alert_cfg = preflight_admin_alert()
        test_cfg = preflight_forward_config(chat_id)
        user_cfg = preflight_user_translation(chat_id, test_cfg)
        labels = preflight_labels()
        preflight_data_directory()
        try:
            store = Store("data/messages.sqlite3")
        except (OSError, sqlite3.Error):
            raise PreflightFailure("sqlite_database_unavailable") from None
        builder = Application.builder().token(token).concurrent_updates(False).post_shutdown(close_store)
        needs_retention = getattr(store, "has_outbox", False) is True
        if user_cfg is not None or needs_retention:
            builder = builder.post_init(start_outbox).post_stop(stop_outbox)
        app = builder.build()
        app.bot_data.update(chat_id=chat_id, thread_id=thread_id, bot_id=bot_id, api_key=api_key,
                            store=store, rate_limit=RateLimit(), labels=labels)
        if admin_alert_cfg is not None:
            app.bot_data["admin_alert"] = admin_alert_cfg
        if needs_retention:
            app.bot_data["outbox_retention"] = True
        if user_cfg is not None:
            from secondary_outbox import Outbox
            user_store = open_user_store()
            try:
                engine = Outbox(user_store.db, user_cfg.pop("key"), LOGGER, admin_alert=admin_alert_cfg,
                                reply_mode=True, allowed_chat=user_cfg["chat_id"], allowed_thread=user_cfg["thread_ids"])
            except Exception:
                user_store.close()
                raise PreflightFailure("user_translation_outbox_unavailable") from None
            user_cfg.update(store=user_store, rate_limit=RateLimit(), api_key=api_key, labels=labels, user_reply_outbox=engine)
            app.bot_data["user_translation"] = user_cfg
        if test_cfg is not None:
            test_cfg.update(api_key=api_key, labels=labels,
                            store=open_forward_store("data/forward_test.sqlite3", "data/messages.sqlite3"),
                            rate_limit=RateLimit())
            app.bot_data["forward_test"] = test_cfg
        app.add_handler(MessageHandler(filters.ALL, route_update if test_cfg is not None or user_cfg is not None else handle))
        app.add_error_handler(on_error)
        log_status("started")
        app.run_polling(allowed_updates=["message"], drop_pending_updates=False)
    except Exception as exc:
        # No exception text, environment values, paths, labels or traceback.
        reason = exc.reason if isinstance(exc, PreflightFailure) else "startup_initialization_failed"
        LOGGER.error("status=startup_failed reason=%s", reason)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
