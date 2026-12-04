"""Convert documented Rich Message fields to plain text and UTF-16 entities."""
from bisect import bisect_right
from collections.abc import Mapping
import json
import re
from urllib.parse import urlsplit

from telegram import MessageEntity


TEXT_BLOCKS = {'paragraph', 'heading', 'footer', 'pullquote', 'expandable_blockquote'}
MEDIA = {'photo', 'video', 'animation', 'audio', 'document', 'voice_note'}
BLOCKED = {'pre', 'mathematical_expression', 'map', 'thinking'}
FORMATTING = {'bold', 'italic', 'underline', 'strikethrough', 'spoiler', 'marked'}
LITERALS = {'mention': 'username', 'hashtag': 'hashtag', 'bot_command': 'bot_command',
            'phone_number': 'phone_number'}
TEXT_BLOCKED = {'date_time', 'text_mention', 'subscript', 'superscript', 'code',
                'mathematical_expression', 'email_address', 'bank_card_number',
                'ton_address', 'cashtag',
                'anchor_link', 'reference', 'reference_link'}
ACTIONS = {'url', 'callback_data', 'web_app', 'login_url', 'switch_inline_query',
           'switch_inline_query_current_chat', 'switch_inline_query_chosen_chat',
           'copy_text', 'disabled'}
TABLE_MARKER = re.compile(r'__RICH_CELL_(?:START|END)_[0-9]+__')
PAIRED_MARKER = re.compile(r'__(HASHTAG|SPOILER|TEXT_LINK)_(START|END)_(\d+)__')
NUMBER = re.compile(r'\d+(?:[.,:/–-]\d+)*')
HASHTAG_REGION = re.compile(r'(__HASHTAG_START_(\d+)__).*?(__HASHTAG_END_\2__)', re.DOTALL)


class RichFailure(ValueError):
    def __init__(self, reason='invalid_structure', path='rich', kind='unknown', category='malformed'):
        super().__init__(reason)
        self.reason, self.path, self.kind, self.category = reason, path, kind, category


def rich_content(message):
    native = getattr(message, 'rich_message', None)
    return native if native is not None else (getattr(message, 'api_kwargs', None) or {}).get('rich_message')


def units(text):
    return len(text.encode('utf-16-le')) // 2


class Extractor:
    def __init__(self):
        self.pieces = []
        self.entities = []
        self.coordinates = []
        self.offset = self.nodes = 0

    def check(self, depth, path, kind):
        self.nodes += 1
        if depth > 16 or self.nodes > 4000:
            raise RichFailure('structure_limit', path, kind, 'limit')

    def add(self, text, path, kind):
        if not isinstance(text, str):
            raise RichFailure('expected_text', path, kind)
        self.append(text, path, kind)

    def append(self, text, path, kind):
        try:
            self.offset += units(text)
        except UnicodeError:
            raise RichFailure('invalid_unicode', path, kind) from None
        if self.offset > 65536:
            raise RichFailure('size_limit', path, kind, 'limit')
        self.pieces.append(text)

    @staticmethod
    def obj(value, path, kind):
        if hasattr(value, 'to_dict'):
            value = value.to_dict()
        if not isinstance(value, Mapping):
            raise RichFailure('expected_object', path, kind)
        return value

    @staticmethod
    def fields(value, allowed, path, kind):
        if set(value) - allowed:
            raise RichFailure('unexpected_field', path, kind)

    @staticmethod
    def array(value, path, kind, *, empty=False):
        if not isinstance(value, (list, tuple)) or (not empty and not value):
            raise RichFailure('expected_array', path, kind)
        return value

    def rt(self, value, path, depth):
        self.check(depth, path, 'rich_text')
        if isinstance(value, str):
            if '__RICH_CELL' in value:
                raise RichFailure('reserved_marker', path, 'rich_text')
            self.add(value, path, 'rich_text')
            return
        if isinstance(value, (list, tuple)):
            for i, item in enumerate(value):
                self.rt(item, f'{path}[{i}]', depth + 1)
            return
        value = self.obj(value, path, 'rich_text')
        kind = value.get('type')
        start = self.offset
        if kind == 'custom_emoji':
            self.fields(value, {'type', 'alternative_text', 'custom_emoji_id'}, path, kind)
            emoji_id = value.get('custom_emoji_id')
            if not isinstance(emoji_id, str) or not emoji_id:
                raise RichFailure('missing_emoji_id', path, kind)
            alternative = value.get('alternative_text')
            if not isinstance(alternative, str) or '__RICH_CELL' in alternative:
                raise RichFailure('invalid_emoji_text', path, kind)
            self.add(alternative, path, kind)
            self.entity(kind, start, path, custom_emoji_id=emoji_id)
        elif isinstance(kind, str) and kind in LITERALS:
            field = LITERALS[kind]
            self.fields(value, {'type', 'text', field}, path, kind)
            label, literal = value.get('text'), value.get(field)
            if not isinstance(label, str) or not isinstance(literal, str) or not literal:
                raise RichFailure('invalid_literal', path, kind)
            # Plain Telegram entities cannot represent a separate destination and label here.
            if label != literal and not (kind == 'mention' and label == '@' + literal
                                         or kind == 'hashtag' and label == '#' + literal
                                         or kind == 'bot_command' and label == '/' + literal):
                raise RichFailure('distinct_literal_label', path, kind, 'unsupported')
            self.rt(label, f'{path}.text', depth + 1)
            self.entity(kind, start, path)
        elif kind == 'anchor':
            self.anchor(value, path)
        elif kind == 'button':
            self.fields(value, {'type', 'button'}, path, kind)
            self.button(value.get('button'), f'{path}.button', depth + 1)
        elif isinstance(kind, str) and kind in FORMATTING | {'url'}:
            self.fields(value, {'type', 'text', 'url'} if kind == 'url' else {'type', 'text'}, path, kind)
            self.rt(value.get('text'), f'{path}.text', depth + 1)
            if kind == 'url':
                url = value.get('url')
                if not isinstance(url, str) or not url.strip():
                    raise RichFailure('missing_url', path, kind)
                self.entity('text_link', start, path, url=url)
            elif kind != 'marked':
                self.entity(kind, start, path)
        else:
            self.unsupported(kind, TEXT_BLOCKED, path, 'rich_text')

    @staticmethod
    def unsupported(kind, known, path, context):
        if not isinstance(kind, str) or not kind:
            raise RichFailure('missing_type', path, context)
        raise RichFailure('unsupported_' + context, path, kind if kind in known else 'unknown', 'unsupported')

    def entity(self, kind, start, path, **kwargs):
        if self.offset == start:
            raise RichFailure('empty_entity', path, kind)
        self.entities.append(MessageEntity(kind, start, self.offset - start, **kwargs))

    def anchor(self, value, path):
        self.fields(value, {'type', 'name'}, path, 'anchor')
        if not isinstance(value.get('name'), str):
            raise RichFailure('missing_anchor_name', path, 'anchor')

    def button(self, value, path, depth):
        self.check(depth, path, 'button')
        value = self.obj(value, path, 'button')
        self.fields(value, {'text', 'style'} | ACTIONS, path, 'button')
        actions = ACTIONS & value.keys()
        if len(actions) != 1 or value[next(iter(actions))] is None:
            raise RichFailure('invalid_button_action', path, 'button')
        start = self.offset
        self.rt(value.get('text'), f'{path}.text', depth + 1)
        if self.offset == start:
            raise RichFailure('empty_button_label', path, 'button')
        if 'url' in actions:
            url = value['url']
            try:
                parsed = urlsplit(url) if isinstance(url, str) else None
            except ValueError:
                parsed = None
            if not parsed or parsed.scheme not in {'http', 'https'} or not parsed.hostname or any(c.isspace() or ord(c) < 32 for c in url):
                raise RichFailure('unsupported_button_url', path, 'button', 'unsupported')
            self.entity('text_link', start, path, url=url)

    def blocks(self, items, path, depth, gallery_captions=None):
        start = self.offset
        for i, item in enumerate(self.array(items, path, 'block')):
            size, offset = len(self.pieces), self.offset
            item_path = f'{path}[{i}]'
            self.check(depth, item_path, 'block')
            if offset > start:
                self.append('\n\n', item_path, 'block')
            content_start = self.offset
            self.block(self.obj(item, item_path, 'block'), item_path, depth, gallery_captions)
            if self.offset == content_start:
                del self.pieces[size:]
                self.offset = offset

    def block(self, item, path, depth, gallery_captions):
        kind = item.get('type')
        if not isinstance(kind, str):
            self.unsupported(kind, BLOCKED, path, 'block')
        if kind in TEXT_BLOCKS and not (kind == 'expandable_blockquote' and 'blocks' in item):
            extras = {'size'} if kind == 'heading' else ({'credit'} if kind in {'pullquote', 'expandable_blockquote'} else set())
            self.fields(item, {'type', 'text'} | extras, path, kind)
            if kind == 'heading' and (type(item.get('size')) is not int or not 1 <= item['size'] <= 6):
                raise RichFailure('invalid_heading_size', path, kind)
            self.rt(item.get('text'), f'{path}.text', depth + 1)
            self.credit(item, path, depth)
        elif kind in {'blockquote', 'expandable_blockquote', 'details'}:
            extra = {'summary', 'is_open'} if kind == 'details' else {'credit'}
            self.fields(item, {'type', 'blocks'} | extra, path, kind)
            if kind == 'details':
                self.rt(item.get('summary'), f'{path}.summary', depth + 1)
                self.append('\n\n', path, kind)
            self.blocks(item.get('blocks'), f'{path}.blocks', depth + 1)
            self.credit(item, path, depth)
        elif kind == 'list':
            self.fields(item, {'type', 'items'}, path, kind)
            for i, entry in enumerate(self.array(item.get('items'), f'{path}.items', kind)):
                entry_path = f'{path}.items[{i}]'
                self.check(depth + 1, entry_path, kind)
                entry = self.obj(entry, entry_path, kind)
                self.fields(entry, {'label', 'blocks', 'has_checkbox', 'is_checked', 'value', 'type'}, entry_path, kind)
                label = entry.get('label')
                if not isinstance(label, str) or not label or '__RICH_CELL' in label:
                    raise RichFailure('invalid_list_label', entry_path, kind)
                self.append(('\n' if i else '') + label + ' ', entry_path, kind)
                if entry.get('has_checkbox'):
                    self.append('[x] ' if entry.get('is_checked') else '[ ] ', entry_path, kind)
                before = self.offset
                self.blocks(entry.get('blocks'), f'{entry_path}.blocks', depth + 1)
                if self.offset == before:
                    raise RichFailure('empty_list_item', entry_path, kind)
        elif kind in {'collage', 'slideshow'}:
            self.fields(item, {'type', 'blocks', 'caption'}, path, kind)
            seen = gallery_captions if gallery_captions is not None else set()
            start = self.offset
            self.blocks(item.get('blocks'), f'{path}.blocks', depth + 1, seen)
            self.caption(item, path, depth, seen, separator=self.offset > start)
        elif kind in MEDIA:
            extras = {'has_spoiler'} if kind in {'photo', 'video', 'animation'} else set()
            self.fields(item, {'type', kind, 'caption'} | extras, path, kind)
            media = item.get(kind)
            if kind == 'photo':
                for i, size in enumerate(self.array(media, f'{path}.photo', kind)):
                    self.check(depth + 1, f'{path}.photo[{i}]', kind)
                    self.obj(size, f'{path}.photo[{i}]', kind)
            else:
                self.obj(media, f'{path}.{kind}', kind)
            self.caption(item, path, depth, gallery_captions)
        elif kind == 'table':
            self.table(item, path, depth)
        elif kind == 'buttons':
            self.fields(item, {'type', 'buttons', 'align'}, path, kind)
            for i, button in enumerate(self.array(item.get('buttons'), f'{path}.buttons', kind)):
                if i:
                    self.append('\n', path, kind)
                self.button(button, f'{path}.buttons[{i}]', depth + 1)
        elif kind == 'divider':
            self.fields(item, {'type'}, path, kind)
        elif kind == 'anchor':
            self.anchor(item, path)
        else:
            self.unsupported(kind, BLOCKED, path, 'block')

    def credit(self, value, path, depth):
        if 'credit' in value:
            self.append('\n', path, 'credit')
            self.rt(value['credit'], f'{path}.credit', depth + 1)

    def caption(self, item, path, depth, seen, separator=False):
        if 'caption' not in item:
            return
        path = f'{path}.caption'
        value = self.obj(item['caption'], path, 'caption')
        self.fields(value, {'text', 'credit'}, path, 'caption')
        size, entity_start, offset = len(self.pieces), len(self.entities), self.offset
        if separator:
            self.append('\n\n', path, 'caption')
        content_start, content_offset = len(self.pieces), self.offset
        self.rt(value.get('text'), f'{path}.text', depth + 1)
        self.credit(value, path, depth)
        if seen is not None:
            signature = (''.join(self.pieces[content_start:]), tuple(
                (e.type, e.offset - content_offset, e.length, e.url, e.custom_emoji_id)
                for e in self.entities[entity_start:]))
            if signature in seen:
                del self.pieces[size:]
                del self.entities[entity_start:]
                self.offset = offset
            else:
                seen.add(signature)

    def table(self, item, path, depth):
        self.fields(item, {'type', 'cells', 'caption', 'is_bordered', 'is_striped', 'is_compact'}, path, 'table')
        rows = self.array(item.get('cells'), f'{path}.cells', 'table')
        if len(rows) > 500:
            raise RichFailure('structure_limit', path, 'table', 'limit')
        occupied = [set() for _ in rows]
        if 'caption' in item:
            self.rt(item['caption'], f'{path}.caption', depth + 1)
            self.append('\n', path, 'table')
        table_number = 1 + sum(label.startswith('Table ') for label in self.coordinates)
        self.cell(f'Table {table_number}', None, path, depth)
        for r, row in enumerate(rows):
            column = 0
            for i, value in enumerate(self.array(row, f'{path}.cells[{r}]', 'table', empty=True)):
                cell_path = f'{path}.cells[{r}][{i}]'
                self.check(depth + 1, cell_path, 'table')
                cell = self.obj(value, cell_path, 'table')
                self.fields(cell, {'text', 'is_header', 'rowspan', 'colspan', 'align', 'valign'}, cell_path, 'table')
                while column in occupied[r]:
                    column += 1
                height, width = cell.get('rowspan', 1), cell.get('colspan', 1)
                if (type(height) is not int or type(width) is not int or not 1 <= height <= len(rows) - r
                        or not 1 <= width <= 20 - column):
                    raise RichFailure('invalid_cell_span', cell_path, 'table')
                columns = set(range(column, column + width))
                for covered in occupied[r:r + height]:
                    if covered & columns:
                        raise RichFailure('overlapping_cell_span', cell_path, 'table')
                    covered.update(columns)
                if 'text' in cell:
                    label = f'R{r + 1}C{column + 1}'
                    if height > 1 or width > 1:
                        label += f'–R{r + height}C{column + width}'
                    if cell.get('is_header'):
                        label += ' (header)'
                    self.cell(label + ': ', cell['text'], cell_path, depth)
                column += width
        if not all(occupied):
            raise RichFailure('empty_table_row', path, 'table')

    def cell(self, label, text, path, depth):
        index = len(self.coordinates)
        self.coordinates.append(label)
        self.append(f'__RICH_CELL_START_{index}__', path, 'table')
        if text is not None:
            self.rt(text, f'{path}.text', depth + 1)
        elif not label.startswith('Table '):
            raise RichFailure('expected_text', path, 'table')
        self.append(f'__RICH_CELL_END_{index}__', path, 'table')


def extract(rich, *, coordinates=None):
    parser = Extractor()
    rich = parser.obj(rich, 'rich', 'message')
    parser.fields(rich, {'blocks', 'is_rtl'}, 'rich', 'message')
    parser.blocks(rich.get('blocks'), 'blocks', 0)
    text = ''.join(parser.pieces)
    if not TABLE_MARKER.sub('', text).strip():
        raise RichFailure('no_text', category='empty')
    if coordinates is not None:
        coordinates.extend(parser.coordinates)
    return text, tuple(parser.entities)


def table_markers(coordinates):
    return [f'__RICH_CELL_{side}_{i}__' for i in range(len(coordinates)) for side in ('START', 'END')]


def check_table_markers(text, coordinates, *, category='translation'):
    expected = table_markers(coordinates)
    actual = TABLE_MARKER.findall(text)
    if '__RICH_CELL' in TABLE_MARKER.sub('', text):
        reason = 'malformed_marker'
    elif set(actual) - set(expected):
        reason = 'marker_unexpected'
    elif len(actual) != len(set(actual)):
        reason = 'marker_duplicate'
    elif set(expected) - set(actual):
        reason = 'marker_missing'
    elif actual != expected:
        reason = 'marker_order_mismatch'
    else:
        return
    raise RichFailure(reason, 'blocks', 'table', category)


def check_table_entity_boundaries(text, entities):
    # All offsets are UTF-16. Verify before masking can replace any spans.
    marker_spans = []
    offset = position = 0
    for match in TABLE_MARKER.finditer(text):
        start = offset + units(text[position:match.start()])
        offset, position = start + len(match.group()), match.end()
        marker_spans.append((start, offset))
    ends = [end for _, end in marker_spans]
    for entity in entities:
        index = bisect_right(ends, entity.offset)
        if index < len(marker_spans) and marker_spans[index][0] < entity.offset + entity.length:
            raise RichFailure('table_entity_boundary', 'blocks', 'table')


SEGMENT_SCHEMA = {
    'type': 'array',
    'items': {
        'type': 'object',
        'properties': {'id': {'type': 'integer'}, 'text': {'type': 'string'}},
        'required': ['id', 'text'],
        'additionalProperties': False,
    },
}


class TableSegments:
    """Keep the table skeleton locally. Send only nonblank, already masked text."""
    def __init__(self, masked, coordinates, protected_markers):
        check_table_markers(masked, coordinates, category='malformed')
        self.protected_markers = protected_markers
        self.parts = TABLE_MARKER.split(masked)
        self.markers = TABLE_MARKER.findall(masked)
        self.segments = {}
        for index, part in enumerate(self.parts):
            if not part.strip():
                continue
            active = set()
            for family, side, marker_id in PAIRED_MARKER.findall(part):
                pair = (family, marker_id)
                if side == 'START' and pair not in active:
                    active.add(pair)
                elif side == 'END' and pair in active:
                    active.remove(pair)
                else:
                    raise RichFailure('segment_entity_boundary', f'blocks.segments[{index}]', 'table')
            if active:
                raise RichFailure('segment_entity_boundary', f'blocks.segments[{index}]', 'table')
            self.segments[index] = part.strip()

    def request_json(self):
        return json.dumps([{'id': i, 'text': text} for i, text in self.segments.items()],
                          ensure_ascii=False, separators=(',', ':'))

    def reassemble(self, response):
        def reject(reason, path='blocks'):
            raise RichFailure(reason, path, 'table', 'translation')

        def unique_keys(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    reject('segment_field_duplicate')
                result[key] = value
            return result

        try:
            rows = json.loads(response, object_pairs_hook=unique_keys)
        except (json.JSONDecodeError, RecursionError, TypeError):
            reject('segment_invalid_json')
        if not isinstance(rows, list):
            reject('segment_invalid_structure')
        translated = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'id', 'text'} or type(row['id']) is not int:
                reject('segment_invalid_structure')
            index, value = row['id'], row['text']
            if index not in self.segments:
                reject('segment_id_unexpected')
            path = f'blocks.segments[{index}]'
            if index in translated:
                reject('segment_id_duplicate', path)
            if not isinstance(value, str) or not value.strip():
                reject('segment_invalid_text', path)
            try:
                units(value)
            except UnicodeError:
                reject('segment_invalid_text', path)
            if '__RICH_CELL' in value:
                reject('malformed_marker', path)
            # validate_tables checks cell segments. Check prose here as well, so a
            # marker cannot move between prose segments while preserving global order.
            if (index % 2 == 0
                    and self.protected_markers.findall(value) != self.protected_markers.findall(self.segments[index])):
                reject('segment_entity_mismatch', path)
            original = self.parts[index]
            leading = original[:len(original) - len(original.lstrip())]
            trailing = original[len(original.rstrip()):]
            translated[index] = leading + value.strip() + trailing
        if self.segments.keys() - translated.keys():
            reject('segment_id_missing')
        parts = [translated.get(i, part) for i, part in enumerate(self.parts)]
        return ''.join(part + marker for part, marker in zip(parts, [*self.markers, '']))


def validate_tables(source, translated, coordinates, protected_markers):
    if not coordinates:
        return
    check_table_markers(source, coordinates, category='malformed')
    check_table_markers(translated, coordinates)
    before, after = TABLE_MARKER.split(source), TABLE_MARKER.split(translated)
    def numbers(cell):
        # A translated tag can legitimately add digits. Its boundaries and content
        # are validated separately, as are all other protected marker IDs.
        cell = HASHTAG_REGION.sub(r"\1\3", cell)
        return NUMBER.findall(protected_markers.sub(' ', cell))

    for index, label in enumerate(coordinates):
        path = f'blocks.cells[{index}]'
        original, result = before[2 * index + 1], after[2 * index + 1]
        if label.startswith('Table '):
            if result.strip():
                raise RichFailure('table_boundary_changed', path, 'table', 'translation')
        elif after[2 * index].strip():
            raise RichFailure('table_cell_boundary_changed', path, 'table', 'translation')
        elif bool(original.strip()) != bool(result.strip()):
            raise RichFailure('table_cell_empty_mismatch', path, 'table', 'translation')
        elif protected_markers.findall(original) != protected_markers.findall(result):
            raise RichFailure('table_cell_entity_mismatch', path, 'table', 'translation')
        elif numbers(original) != numbers(result):
            raise RichFailure('table_cell_number_mismatch', path, 'table', 'translation')


def render_tables(text, entities, coordinates):
    check_table_markers(text, coordinates)
    edits, pieces, position, source_offset = [], [], 0, 0
    ends, deltas = [], [0]
    for index, match in enumerate(TABLE_MARKER.finditer(text)):
        gap = text[position:match.start()]
        start = source_offset + units(gap)
        end = start + len(match.group())
        replacement = '\n' + coordinates[index // 2] if index % 2 == 0 else ''
        pieces.extend((gap, replacement))
        position, source_offset = match.end(), end
        edits.append((start, end))
        ends.append(end)
        deltas.append(deltas[-1] + units(replacement) - (end - start))
    pieces.append(text[position:])

    def remap(offset):
        return offset + deltas[bisect_right(ends, offset)]

    for entity in entities:
        next_marker = bisect_right(ends, entity.offset)
        if next_marker < len(edits) and edits[next_marker][0] < entity.offset + entity.length:
            raise RichFailure('table_entity_boundary', 'blocks', 'table', 'translation')
    adjusted = [MessageEntity(e.type, remap(e.offset), remap(e.offset + e.length) - remap(e.offset), url=e.url)
                for e in entities]
    return ''.join(pieces), adjusted


class ContentView:
    """Delegate identity, reply and envelope to the original Message only."""
    def __init__(self, message, text, entities):
        self.original = message
        self.text, self.entities = text, entities

    def __getattr__(self, name):
        return getattr(self.original, name)
