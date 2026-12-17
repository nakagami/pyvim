import os
import string
import unicodedata
from types import SimpleNamespace
from prompt_toolkit.application import get_app
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.vi_state import CharacterFind, InputMode
from prompt_toolkit.key_binding.bindings.vi import (
    TextObjectType,
    TextObject,
    Keys,
)
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent as E
from prompt_toolkit.clipboard import ClipboardData
from prompt_toolkit.filters import Condition, has_focus, is_read_only
from prompt_toolkit.filters.app import (
    in_paste_mode,
    is_multiline,
    vi_insert_mode,
    vi_navigation_mode,
    vi_replace_mode,
    vi_replace_single_mode,
    vi_selection_mode,
)
from prompt_toolkit.selection import PasteMode, SelectionType

from .vi import create_text_object_decorator
from .document import Document
from .word_motion import _char_class, w_forward, b_backward, e_forward
from .commands.commands import write_and_quit, quit
from .clipboard import copy_to_system_clipboard


__all__ = ("create_key_bindings",)


vi_register_names = string.ascii_lowercase + "0123456789"


def _clear_operator(event: E) -> None:
    vi_state = event.app.vi_state
    vi_state.operator_func = None
    vi_state.operator_event = None
    vi_state.operator_register = None
    vi_state.operator_arg = None
    event.app.key_processor._editor._pending_register_operator = None


def _finish_operator(event: E) -> None:
    _clear_operator(event)
    event.app.key_processor._editor._finish_edit_command_after_key = True


def _get_register_event(event: E) -> E:
    """
    Return the event that contains the register name in key_sequence[1].

    In navigation mode, the operator key binding (e.g. '"', 'a', 'd') is stored
    in vi_state.operator_event.  In visual/selection mode the operator is applied
    directly and vi_state.operator_func is not set, so `event` itself holds the
    full key sequence including the '"' prefix.
    """
    vi_state = event.app.vi_state
    if vi_state.operator_func is not None:
        # Navigation mode: operator_event contains '"', reg, operator_key.
        return vi_state.operator_event
    # Selection mode: event itself contains the full sequence.
    return event


def _operator_key(event: E) -> str | None:
    vi_state = event.app.vi_state
    operator_event = getattr(vi_state, "operator_event", None)
    if operator_event is not None and operator_event.key_sequence:
        return operator_event.key_sequence[-1].data
    if event.key_sequence:
        return event.key_sequence[-1].data
    return None


def _register_name(event: E) -> str | None:
    vi_state = event.app.vi_state
    register = getattr(vi_state, "operator_register", None)
    if register is not None:
        return register

    reg_event = _get_register_event(event)
    sequence = getattr(reg_event, "key_sequence", ())
    if len(sequence) > 1 and sequence[0].data == '"':
        return sequence[1].data
    return None


def _store_clipboard_data(event: E, clipboard_data, register: str | None = None) -> None:
    if clipboard_data is None or register == "_":
        return

    if register is not None and register in vi_register_names:
        event.app.vi_state.named_registers[register] = clipboard_data

    event.app.clipboard.set_data(clipboard_data)


def _linewise_rows(text_object: TextObject, buff) -> tuple[int, int]:
    selection = getattr(text_object, "_selection_state", None)
    if selection is not None:
        if selection.type == SelectionType.LINES:
            start_row = buff.document.translate_index_to_position(
                selection.original_cursor_position
            )[0]
            end_row = buff.document.translate_index_to_position(
                buff.cursor_position
            )[0]
            return tuple(sorted((start_row, end_row)))
        start, end = sorted(
            [selection.original_cursor_position, buff.cursor_position]
        )
    else:
        start, end = text_object.operator_range(buff.document)
        start += buff.cursor_position
        end += buff.cursor_position

    start_row = buff.document.translate_index_to_position(start)[0]
    if text_object.type == TextObjectType.LINEWISE:
        end_row = buff.document.translate_index_to_position(end)[0]
    elif end > start:
        end_row = buff.document.translate_index_to_position(end - 1)[0]
    else:
        end_row = start_row
    return start_row, end_row


def _visual_replay_keys(event: E, buff, operator: str) -> list[KeyPress]:
    selection = buff.selection_state
    start = selection.original_cursor_position
    end = buff.cursor_position
    start_row, start_col = buff.document.translate_index_to_position(
        min(start, end)
    )
    end_row, end_col = buff.document.translate_index_to_position(
        max(start, end)
    )

    if selection.type == SelectionType.LINES:
        keys = [KeyPress("V", data="V")]
        keys.extend(
            KeyPress("j", data="j")
            for _ in range(abs(end_row - start_row))
        )
    else:
        if selection.type == SelectionType.BLOCK:
            mode = Keys.ControlV
        else:
            mode = "v"
        keys = [KeyPress(mode, data=mode if isinstance(mode, str) else "")]
        keys.extend(
            KeyPress("j", data="j")
            for _ in range(abs(end_row - start_row))
        )
        horizontal_delta = end_col - start_col
        keys.extend(
            KeyPress("l", data="l")
            for _ in range(abs(horizontal_delta))
        )

    register = _register_name(event)
    if register is not None:
        keys.extend(
            [
                KeyPress('"', data='"'),
                KeyPress(register, data=register),
            ]
        )
    keys.append(KeyPress(operator, data=operator))
    return keys


def _linewise_edit(
    buff,
    start_row: int,
    end_row: int,
    change: bool,
) -> tuple[Document, object]:
    lines = buff.document.lines
    start_row = max(0, min(start_row, len(lines) - 1))
    end_row = max(start_row, min(end_row, len(lines) - 1))
    deleted = lines[start_row : end_row + 1]
    before = lines[:start_row]
    after = lines[end_row + 1 :]

    if change:
        first = deleted[0] if deleted else ""
        indent = first[: len(first) - len(first.lstrip(" "))]
        new_lines = before + [indent] + after
        cursor_position = (
            len("\n".join(before)) + (1 if before else 0) + len(indent)
        )
    else:
        new_lines = before + after
        if after:
            first_after = after[0]
            if first_after == "" and len(after) == 1 and before:
                last = before[-1]
                cursor_position = len("\n".join(before[:-1])) + (
                    1 if len(before) > 1 else 0
                )
                cursor_position += len(last) - len(last.lstrip(" "))
            else:
                cursor_position = (
                    len("\n".join(before)) + (1 if before else 0)
                    + len(first_after)
                    - len(first_after.lstrip(" "))
                )
        elif before:
            last = before[-1]
            cursor_position = len("\n".join(before[:-1])) + (
                1 if len(before) > 1 else 0
            )
            cursor_position += len(last) - len(last.lstrip(" "))
        else:
            cursor_position = 0

    new_text = "\n".join(new_lines)
    return (
        Document(new_text, cursor_position=min(cursor_position, len(new_text))),
        ClipboardData("\n".join(deleted), SelectionType.LINES),
    )


def _cut_block(text_object: TextObject, buff):
    selection = getattr(text_object, "_selection_state", None)
    if selection is not None:
        start, end = sorted(
            [selection.original_cursor_position, buff.cursor_position]
        )
    else:
        start, end = text_object.operator_range(buff.document)
        start += buff.cursor_position
        end += buff.cursor_position

    start_row, start_col = buff.document.translate_index_to_position(start)
    end_row, end_col = buff.document.translate_index_to_position(end)
    from_col, to_col = sorted((start_col, end_col))
    lines = list(buff.document.lines)
    cut_parts = []

    for row in range(start_row, end_row + 1):
        line = lines[row]
        if from_col > len(line):
            cut_parts.append("")
            continue
        line_end = min(len(line), to_col + 1)
        cut_parts.append(line[from_col:line_end])
        lines[row] = line[:from_col] + line[line_end:]

    remaining = "\n".join(lines)
    new_cursor = buff.document.translate_row_col_to_index(start_row, min(from_col, len(lines[start_row])))
    return (
        Document(remaining, cursor_position=min(new_cursor, len(remaining))),
        ClipboardData("\n".join(cut_parts), SelectionType.BLOCK),
    )


def _cut_text_object(text_object: TextObject, buff):
    selection = getattr(text_object, "_selection_state", None)
    if selection is not None and selection.type == SelectionType.CHARACTERS:
        start, end = sorted(
            [selection.original_cursor_position, buff.cursor_position]
        )
        if start > end:
            return None, None, None
        return (
            Document(
                buff.text[:start] + buff.text[end + 1 :],
                cursor_position=start,
            ),
            ClipboardData(buff.text[start : end + 1], SelectionType.CHARACTERS),
            start,
        )

    if text_object.type == TextObjectType.LINEWISE:
        start_row, end_row = _linewise_rows(text_object, buff)
        document, clipboard_data = _linewise_edit(
            buff, start_row, end_row, change=False
        )
        start = buff.document.translate_row_col_to_index(
            start_row,
            min(buff.document.cursor_position_col, len(buff.document.lines[start_row])),
        )
        return document, clipboard_data, start

    if text_object.type == TextObjectType.BLOCK:
        document, clipboard_data = _cut_block(text_object, buff)
        start, _ = sorted(
            [
                getattr(
                    getattr(text_object, "_selection_state", None),
                    "original_cursor_position",
                    buff.cursor_position + text_object.operator_range(buff.document)[0],
                ),
                buff.cursor_position,
            ]
        )
        return document, clipboard_data, start

    start, end = text_object.operator_range(buff.document)
    start += buff.cursor_position
    end += buff.cursor_position
    if start >= end:
        return None, None, None

    return (
        Document(
            buff.text[:start] + buff.text[end:],
            cursor_position=start,
        ),
        ClipboardData(buff.text[start:end], SelectionType.CHARACTERS),
        start,
    )


def delete_operator(event: E, text_object: TextObject) -> None:
    buff = event.current_buffer
    if text_object is None:
        _finish_operator(event)
        return

    if hasattr(text_object, "_line_end_count"):
        _line_end_operator(
            event,
            text_object._line_end_count,
            _operator_key(event) == "c",
        )
        return

    new_document, clipboard_data, _ = _cut_text_object(text_object, buff)
    if new_document is None:
        _finish_operator(event)
        return
    buff.document = new_document
    _store_clipboard_data(event, clipboard_data, _register_name(event))
    _finish_operator(event)


def change_operator(event: E, text_object: TextObject) -> None:
    buff = event.current_buffer
    if text_object is None:
        _finish_operator(event)
        return

    if text_object.type == TextObjectType.LINEWISE:
        start_row, end_row = _linewise_rows(text_object, buff)
        new_document, clipboard_data = _linewise_edit(
            buff, start_row, end_row, change=True
        )
        buff.document = new_document
    else:
        new_document, clipboard_data, _ = _cut_text_object(text_object, buff)
        if new_document is None:
            _clear_operator(event)
            event.app.vi_state.input_mode = InputMode.INSERT
            return
        buff.document = new_document

    _store_clipboard_data(event, clipboard_data, _register_name(event))
    event.app.vi_state.operator_register = None
    event.app.vi_state.operator_event = None
    event.app.vi_state.operator_arg = None
    event.app.key_processor._editor._pending_register_operator = None

    # Back to insert mode in case of 'change'.
    event.app.vi_state.input_mode = InputMode.INSERT


def yank_operator(event: E, text_object: TextObject) -> None:
    buff = event.current_buffer
    if text_object is None:
        _finish_operator(event)
        return
    new_document, clipboard_data, start = _cut_text_object(text_object, buff)
    if clipboard_data is None:
        _finish_operator(event)
        return
    buff.cursor_position = min(start, len(buff.text))
    _store_clipboard_data(event, clipboard_data, _register_name(event))
    if _register_name(event) != "_" and clipboard_data.text:
        copy_to_system_clipboard(clipboard_data.text)
    event.app.vi_state.operator_register = None
    event.app.vi_state.operator_event = None
    event.app.vi_state.operator_arg = None
    event.app.key_processor._editor._pending_register_operator = None
    event.app.key_processor._editor._finish_edit_command_after_key = True


def _line_end_operator(event: E, count: int, change: bool) -> None:
    buff = event.current_buffer
    lines = buff.document.lines
    row = buff.document.cursor_position_row
    col = buff.document.cursor_position_col
    target_row = min(row + max(1, count) - 1, len(lines) - 1)
    prefix = lines[row][:col]
    if not change and count == 1 and not lines[row][col:]:
        _finish_operator(event)
        return
    after = lines[target_row + 1 :]

    deleted_lines = [lines[row][col:]] + lines[row + 1 : target_row + 1]
    deleted = "\n".join(deleted_lines)

    before = lines[:row]
    if change or count == 1 or prefix:
        new_lines = before + [prefix] + after
    else:
        new_lines = before + after

    new_text = "\n".join(new_lines)
    cursor_row = len(before) if (change or count == 1 or prefix) else len(before)
    if not new_lines:
        cursor_position = 0
    else:
        cursor_row = min(cursor_row, len(new_lines) - 1)
        cursor_position = Document(new_text).translate_row_col_to_index(
            cursor_row, min(len(prefix), len(new_lines[cursor_row]))
        )

    buff.document = Document(new_text, cursor_position=cursor_position)
    clipboard_data = ClipboardData(deleted, SelectionType.CHARACTERS)
    _store_clipboard_data(event, clipboard_data, _register_name(event))
    event.app.vi_state.operator_register = None
    event.app.vi_state.operator_event = None
    event.app.vi_state.operator_arg = None

    if change:
        event.app.vi_state.input_mode = InputMode.INSERT
    else:
        event.app.key_processor._editor._finish_edit_command_after_key = True


def _yank_lines(event: E, count: int) -> None:
    buff = event.current_buffer
    lines = buff.document.lines
    row = buff.document.cursor_position_row
    end_row = min(row + max(1, count), len(lines))
    clipboard_data = ClipboardData(
        "\n".join(lines[row:end_row]), SelectionType.LINES
    )
    buff.cursor_position = buff.document.translate_row_col_to_index(
        row, buff.document.cursor_position_col
    )
    _store_clipboard_data(event, clipboard_data, _register_name(event))
    if _register_name(event) != "_" and clipboard_data.text:
        copy_to_system_clipboard(clipboard_data.text)
    event.app.vi_state.operator_register = None
    event.app.key_processor._editor._finish_edit_command_after_key = True


def get_operator_func(key_sequence):
    operators = {
        "d": delete_operator,
        "c": change_operator,
        "y": yank_operator,
    }
    return operators.get(key_sequence[-1].data)


def operator_in_selection(event: E) -> None:
    operator_func = get_operator_func(event.key_sequence)
    buff = event.current_buffer
    selection_state = buff.selection_state
    if operator_func is None or selection_state is None:
        return

    editor = event.app.key_processor._editor
    operator = event.key_sequence[-1].data
    if operator != "y":
        editor.start_edit_command(event)
        editor._last_edit_command = _visual_replay_keys(event, buff, operator)
        editor._skip_current_edit_key = True

    if selection_state.type == SelectionType.LINES:
        text_obj_type = TextObjectType.LINEWISE
    elif selection_state.type == SelectionType.BLOCK:
        text_obj_type = TextObjectType.BLOCK
    else:
        text_obj_type = TextObjectType.INCLUSIVE

    text_object = TextObject(
        selection_state.original_cursor_position - buff.cursor_position,
        type=text_obj_type,
    )
    text_object._selection_state = selection_state
    operator_func(event, text_object)
    buff.selection_state = None


def create_key_bindings(editor):
    """
    Create custom key bindings.

    This starts with the key bindings, defined by `prompt-toolkit`, but adds
    the ones which are specific for the editor.
    """
    kb = KeyBindings()

    text_object = create_text_object_decorator(kb)

    # Filters.
    @Condition
    def vi_buffer_focussed():
        app = get_app()
        if app.layout.has_focus(editor.search_buffer) or app.layout.has_focus(
            editor.command_buffer
        ):
            return False
        return True

    in_insert_mode = vi_insert_mode & vi_buffer_focussed
    in_navigation_mode = vi_navigation_mode & vi_buffer_focussed

    @Condition
    def pending_register():
        return editor._pending_register is not None

    @Condition
    def pending_register_operator():
        return editor._pending_register_operator is not None

    @Condition
    def operator_navigation_mode():
        return (
            vi_buffer_focussed()
            and get_app().vi_state.input_mode == InputMode.NAVIGATION
        )

    def _clear_pending_register():
        editor._pending_register = None
        editor._pending_register_keys = []
        editor._pending_register_count = []

    def _start_registered_operator(event, register, operator, count, keys):
        vi_state = event.app.vi_state
        vi_state.operator_register = register
        vi_state.operator_event = SimpleNamespace(
            key_sequence=keys
            + [event.key_sequence[-1]],
            arg=count,
        )
        vi_state.operator_func = get_operator_func([event.key_sequence[-1]])
        vi_state.operator_arg = count
        has_command_count = bool(keys and keys[-1].data.isdigit())
        if operator != "y":
            editor.start_edit_command(
                SimpleNamespace(
                    key_sequence=keys,
                    arg=1 if has_command_count else count,
                )
            )

    @kb.add('"', Keys.Any, filter=in_navigation_mode, eager=True)
    def _select_register(event: E) -> None:
        editor._pending_register = {
            "name": event.key_sequence[1].data,
            "count": event.arg or 1,
        }
        editor._pending_register_keys = event.key_sequence[:]
        editor._pending_register_count = []

    @kb.add(Keys.Any, filter=in_navigation_mode & pending_register, eager=True)
    def _registered_command(event: E) -> None:
        pending = editor._pending_register
        key = event.data
        if not isinstance(key, str) or not key:
            _clear_pending_register()
            return
        if key.isdigit() and pending.get("operator") is None:
            editor._pending_register_count.append(key)
            return

        count = (
            int("".join(editor._pending_register_count))
            if editor._pending_register_count
            else pending["count"]
        )
        register = pending["name"]
        keys = editor._pending_register_keys + [
            KeyPress(c, data=c) for c in editor._pending_register_count
        ]
        _clear_pending_register()

        if key in "dcy":
            pending["operator"] = key
            editor._pending_register_operator = {
                "name": register,
                "operator": key,
                "count": count,
            }
            _start_registered_operator(
                event,
                register,
                key,
                count,
                keys,
            )
            return

        event.app.vi_state.operator_register = register
        has_command_count = bool(keys and keys[-1].data.isdigit())
        editor.start_edit_command(
            SimpleNamespace(
                key_sequence=keys,
                arg=1 if has_command_count else count,
            )
        )

        if key in ("D", "C"):
            _line_end_operator(event, count, key == "C")
        elif key == "x":
            buff = event.current_buffer
            delete_count = min(
                count, len(buff.document.current_line_after_cursor)
            )
            if delete_count:
                deleted = buff.delete(count=delete_count)
                _store_clipboard_data(
                    event,
                    ClipboardData(deleted, SelectionType.CHARACTERS),
                    register,
                )
            event.app.vi_state.operator_register = None
            editor._finish_edit_command_after_key = True

        elif key == "X":
            buff = event.current_buffer
            delete_count = min(
                count, len(buff.document.current_line_before_cursor)
            )
            if delete_count:
                deleted = buff.delete_before_cursor(count=delete_count)
                _store_clipboard_data(
                    event,
                    ClipboardData(deleted, SelectionType.CHARACTERS),
                    register,
                )
            event.app.vi_state.operator_register = None
            editor._finish_edit_command_after_key = True
        elif key == "s":
            buff = event.current_buffer
            delete_count = min(
                count, len(buff.document.current_line_after_cursor)
            )
            if delete_count:
                deleted = buff.delete(count=delete_count)
                _store_clipboard_data(
                    event,
                    ClipboardData(deleted, SelectionType.CHARACTERS),
                    register,
                )
            event.app.vi_state.operator_register = None
            event.app.vi_state.input_mode = InputMode.INSERT
        elif key in ("p", "P"):
            data = event.app.vi_state.named_registers.get(register)
            if data is not None:
                event.current_buffer.paste_clipboard_data(
                    data,
                    count=count,
                    paste_mode=(
                        PasteMode.VI_AFTER if key == "p" else PasteMode.VI_BEFORE
                    ),
                )
            event.app.vi_state.operator_register = None
            editor._finish_edit_command_after_key = True
        elif key == "Y":
            _yank_lines(event, count)
        else:
            event.app.vi_state.operator_register = None
            editor._finish_edit_command_after_key = True

    def _registered_line_operator(event: E) -> None:
        pending = editor._pending_register_operator
        operator = pending["operator"]
        event.app.vi_state.operator_register = pending["name"]
        event.app.vi_state.operator_func = None
        start_row = event.current_buffer.document.cursor_position_row
        end_row = min(
            start_row + pending["count"] - 1,
            len(event.current_buffer.document.lines) - 1,
        )
        if operator == "d":
            new_document, clipboard_data = _linewise_edit(
                event.current_buffer, start_row, end_row, change=False
            )
            event.current_buffer.document = new_document
            _store_clipboard_data(event, clipboard_data, pending["name"])
            editor._finish_edit_command_after_key = True
        elif operator == "c":
            new_document, clipboard_data = _linewise_edit(
                event.current_buffer, start_row, end_row, change=True
            )
            event.current_buffer.document = new_document
            _store_clipboard_data(event, clipboard_data, pending["name"])
            event.app.vi_state.input_mode = InputMode.INSERT
        else:
            _yank_lines(event, pending["count"])
        event.app.vi_state.operator_register = None
        event.app.vi_state.operator_event = None
        event.app.vi_state.operator_arg = None
        editor._pending_register_operator = None

    @kb.add("d", "d", filter=operator_navigation_mode & pending_register_operator)
    @kb.add("c", "c", filter=operator_navigation_mode & pending_register_operator)
    @kb.add("y", "y", filter=operator_navigation_mode & pending_register_operator)
    @kb.add(
        "d",
        filter=operator_navigation_mode & pending_register_operator,
        eager=True,
    )
    @kb.add(
        "c",
        filter=operator_navigation_mode & pending_register_operator,
        eager=True,
    )
    @kb.add(
        "y",
        filter=operator_navigation_mode & pending_register_operator,
        eager=True,
    )
    def _registered_line_operator_binding(event: E) -> None:
        if editor._pending_register_operator is None:
            if event.key_sequence[-1].data == "c":
                _change_current_line(event)
            elif event.key_sequence[-1].data == "d":
                _delete_line(event)
            else:
                _yank_line(event)
            return
        _registered_line_operator(event)

    @kb.add("U", filter=vi_selection_mode)
    @kb.add("u", filter=vi_selection_mode)
    def _visual_case(event: E) -> None:
        buff = event.current_buffer
        selection = buff.selection_state
        if selection is None:
            return
        ranges = list(buff.document.selection_ranges())
        if not ranges:
            buff.selection_state = None
            return
        chars = list(buff.text)
        transform = str.upper if event.key_sequence[-1].data == "U" else str.lower
        for start, end in ranges:
            chars[start:end] = [transform(c) for c in chars[start:end]]
        start = min(start for start, _ in ranges)
        buff.document = Document("".join(chars), cursor_position=start)
        buff.selection_state = None

    def _visual_word(event: E, include_trailing_whitespace: bool, word: bool):
        buff = event.current_buffer
        selection = buff.selection_state
        if selection is None:
            return
        start, end = buff.document.find_boundaries_of_current_word(
            WORD=word,
            include_trailing_whitespace=include_trailing_whitespace,
        )
        absolute_start = buff.cursor_position + start
        absolute_end = buff.cursor_position + end
        if absolute_end <= absolute_start:
            return
        selection.original_cursor_position = absolute_start
        buff.cursor_position = absolute_end - 1

    @kb.add("i", "w", filter=vi_selection_mode)
    def _visual_inner_word(event: E) -> None:
        _visual_word(event, False, False)

    @kb.add("a", "w", filter=vi_selection_mode)
    def _visual_a_word(event: E) -> None:
        _visual_word(event, True, False)

    @kb.add("i", "W", filter=vi_selection_mode)
    def _visual_inner_WORD(event: E) -> None:
        _visual_word(event, False, True)

    @kb.add("a", "W", filter=vi_selection_mode)
    def _visual_a_WORD(event: E) -> None:
        _visual_word(event, True, True)

    @kb.add("escape")
    def _back_to_navigation(event: E) -> None:
        """
        Escape goes to vi navigation mode.
        """
        buffer = event.current_buffer
        vi_state = event.app.vi_state

        if vi_state.input_mode in (InputMode.INSERT, InputMode.REPLACE):
            editor.finish_edit_command(event)
            buffer.cursor_position += buffer.document.get_cursor_left_position()

        editor.cancel_edit_command()
        vi_state.input_mode = InputMode.NAVIGATION

        if bool(buffer.selection_state):
            buffer.exit_selection()
        event.current_buffer.complete_state = None

    # ** In navigation mode **

    @kb.add("insert", filter=vi_navigation_mode)
    def _insert_mode(event: E) -> None:
        """
        Pressing the Insert key.
        """
        editor.start_edit_command()
        event.app.vi_state.input_mode = InputMode.INSERT

    @kb.add("insert", filter=vi_insert_mode)
    def _navigation_mode(event: E) -> None:
        """
        Pressing the Insert key.
        """
        editor.finish_edit_command(event)
        event.app.vi_state.input_mode = InputMode.NAVIGATION

    @kb.add("y", "y", filter=vi_navigation_mode)
    @kb.add("Y", filter=vi_navigation_mode)
    def _yank_line(event: E) -> None:
        """
        Yank the whole line and copy to system clipboard.
        """
        _yank_lines(event, event.arg or 1)

    @kb.add('"', Keys.Any, "y", "y", filter=vi_navigation_mode)
    def _yank_line_to_register(event: E) -> None:
        """
        Yank the whole line into a named register.  e.g. "ayy
        """
        c = event.key_sequence[1].data
        if c in vi_register_names:
            event.app.vi_state.operator_register = c
            _yank_lines(event, event.arg or 1)

    @kb.add("a", filter=vi_navigation_mode & ~is_read_only)
    # ~IsReadOnly, because we want to stay in navigation mode for
    # read-only buffers.
    def _a(event: E) -> None:
        editor.start_edit_command()

        event.current_buffer.cursor_position += (
            event.current_buffer.document.get_cursor_right_position()
        )
        event.app.vi_state.input_mode = InputMode.INSERT

    @kb.add("A", filter=vi_navigation_mode & ~is_read_only)
    def _A(event: E) -> None:
        editor.start_edit_command()

        event.current_buffer.cursor_position += (
            event.current_buffer.document.get_end_of_line_position()
        )
        event.app.vi_state.input_mode = InputMode.INSERT

    @kb.add("C", filter=vi_navigation_mode & ~is_read_only)
    def _change_until_end_of_line(event: E) -> None:
        """
        Change to end of line.
        Same as 'c$' (which is implemented elsewhere.)
        """
        editor.start_edit_command(event)

        _line_end_operator(event, event.arg or 1, change=True)

    @kb.add("c", "c", filter=vi_navigation_mode & ~is_read_only)
    @kb.add("S", filter=vi_navigation_mode & ~is_read_only)
    def _change_current_line(event: E) -> None:
        """
        Change current line (or following lines with count).
        """
        editor.start_edit_command(event)

        buffer = event.current_buffer
        count = event.arg or 1
        start_row = buffer.document.cursor_position_row
        new_document, clipboard_data = _linewise_edit(
            buffer,
            start_row,
            min(start_row + count - 1, len(buffer.document.lines) - 1),
            change=True,
        )
        buffer.document = new_document
        _store_clipboard_data(event, clipboard_data, _register_name(event))
        event.app.vi_state.operator_register = None
        event.app.vi_state.input_mode = InputMode.INSERT

    @kb.add("D", filter=vi_navigation_mode)
    def _delete_until_end_of_line(event: E) -> None:
        """
        Delete from cursor position until the end of the line.
        """
        editor.start_edit_command(event)

        _line_end_operator(event, event.arg or 1, change=False)

    @kb.add("d", "d", filter=vi_navigation_mode)
    def _delete_line(event: E) -> None:
        """
        Delete line. (Or the following 'n' lines.)
        """
        editor.start_edit_command(event)

        buffer = event.current_buffer
        start_row = buffer.document.cursor_position_row
        new_document, clipboard_data = _linewise_edit(
            buffer,
            start_row,
            min(start_row + (event.arg or 1) - 1, len(buffer.document.lines) - 1),
            change=False,
        )
        buffer.document = new_document
        _store_clipboard_data(event, clipboard_data, _register_name(event))
        event.app.vi_state.operator_register = None
        editor._finish_edit_command_after_key = True

    @kb.add("i", filter=vi_navigation_mode & ~is_read_only)
    def _i(event: E) -> None:
        editor.start_edit_command()

        event.app.vi_state.input_mode = InputMode.INSERT

    @kb.add("I", filter=vi_navigation_mode & ~is_read_only)
    def _I(event: E) -> None:
        editor.start_edit_command()

        event.app.vi_state.input_mode = InputMode.INSERT
        event.current_buffer.cursor_position += (
            event.current_buffer.document.get_start_of_line_position(
                after_whitespace=True
            )
        )

    @kb.add("J", filter=vi_navigation_mode & ~is_read_only)
    def _join(event: E) -> None:
        """
        Join lines.
        """
        editor.start_edit_command()

        for i in range(event.arg):
            event.current_buffer.join_next_line()

        editor.finish_edit_command()

    @kb.add("g", "J", filter=vi_navigation_mode & ~is_read_only)
    def _join_nospace(event: E) -> None:
        """
        Join lines without space.
        """
        editor.start_edit_command()

        for i in range(event.arg):
            event.current_buffer.join_next_line(separator="")

        editor.finish_edit_command()

    @kb.add("p", filter=vi_navigation_mode)
    def _paste(event: E) -> None:
        """
        Paste after
        """
        editor.start_edit_command(event)
        event.current_buffer.paste_clipboard_data(
            event.app.clipboard.get_data(),
            count=event.arg,
            paste_mode=PasteMode.VI_AFTER,
        )
        editor.finish_edit_command()

    @kb.add("P", filter=vi_navigation_mode)
    def _paste_before(event: E) -> None:
        """
        Paste before
        """
        editor.start_edit_command(event)
        event.current_buffer.paste_clipboard_data(
            event.app.clipboard.get_data(),
            count=event.arg,
            paste_mode=PasteMode.VI_BEFORE,
        )
        editor.finish_edit_command()

    @kb.add('"', Keys.Any, "p", filter=vi_navigation_mode)
    def _paste_register(event: E) -> None:
        """
        Paste from named register.
        """
        editor.start_edit_command(event)
        c = event.key_sequence[1].data
        if c in vi_register_names:
            data = event.app.vi_state.named_registers.get(c)
            if data:
                event.current_buffer.paste_clipboard_data(
                    data, count=event.arg, paste_mode=PasteMode.VI_AFTER
                )
        editor.finish_edit_command()

    @kb.add('"', Keys.Any, "P", filter=vi_navigation_mode)
    def _paste_register_before(event: E) -> None:
        """
        Paste (before) from named register.
        """
        editor.start_edit_command(event)
        c = event.key_sequence[1].data
        if c in vi_register_names:
            data = event.app.vi_state.named_registers.get(c)
            if data:
                event.current_buffer.paste_clipboard_data(
                    data, count=event.arg, paste_mode=PasteMode.VI_BEFORE
                )
        editor.finish_edit_command()

    @kb.add("r", filter=vi_navigation_mode)
    def _replace(event: E) -> None:
        """
        Go to 'replace-single'-mode.
        """
        editor.start_edit_command()

        event.app.vi_state.input_mode = InputMode.REPLACE_SINGLE

    @kb.add("R", filter=vi_navigation_mode)
    def _replace_mode(event: E) -> None:
        """
        Go to 'replace'-mode.
        """
        editor.start_edit_command()

        event.app.vi_state.input_mode = InputMode.REPLACE

    @kb.add("s", filter=vi_navigation_mode & ~is_read_only)
    def _substitute(event: E) -> None:
        """
        Substitute with new text
        (Delete character(s) and go to insert mode.)
        """
        editor.start_edit_command()

        buffer = event.current_buffer
        count = min(
            event.arg or 1,
            len(buffer.document.current_line_after_cursor),
        )
        if count:
            text = buffer.delete(count=count)
            event.app.clipboard.set_text(text)
        event.app.vi_state.input_mode = InputMode.INSERT

    @kb.add("x", filter=vi_navigation_mode)
    def _delete(event: E) -> None:
        """
        Delete character.
        """
        buffer = event.current_buffer
        count = min(event.arg, len(buffer.document.current_line_after_cursor))
        if count:
            editor.start_edit_command(event)
            text = event.current_buffer.delete(count=count)
            event.app.clipboard.set_text(text)
            editor.finish_edit_command()

    @kb.add("X", filter=vi_navigation_mode)
    def _delete_before_cursor(event: E) -> None:
        buffer = event.current_buffer
        count = min(event.arg, len(buffer.document.current_line_before_cursor))
        if count:
            editor.start_edit_command(event)
            text = event.current_buffer.delete_before_cursor(count=count)
            event.app.clipboard.set_text(text)
            editor.finish_edit_command()

    @kb.add("<", "<", filter=vi_navigation_mode)
    @kb.add("c-d", filter=in_insert_mode)
    def _unindent(event):
        buffer = event.current_buffer
        document = buffer.document
        cursor_position = buffer.cursor_position
        a = document.cursor_position + document.get_start_of_line_position()
        b = document.cursor_position + document.get_end_of_line_position()
        text = document.text[a:b]

        space_len = len(text) - len(text.lstrip(" "))
        if space_len:
            if space_len % buffer.shiftwidth:
                remove_len = space_len % buffer.shiftwidth
            else:
                remove_len = buffer.shiftwidth
            text = text[remove_len:]
            buffer.text = document.text[:a] + text + document.text[b:]
            buffer.cursor_position = cursor_position - remove_len
        else:
            for i in range(a, b):
                if document.text[i] == "\t":
                    buffer.text = document.text[:i] + document.text[i + 1 :]
                    buffer.cursor_position = cursor_position - 1
                    break

    @kb.add("c-e", filter=vi_insert_mode)
    def _cancel_completion(event: E) -> None:
        """
        Cancel completion. Go back to originally typed text.
        """
        event.current_buffer.cancel_completion()

    @kb.add("c-w", filter=in_insert_mode)
    def _delete_word_before_cursor(event: E) -> None:
        """
        Delete word before cursor (insert mode).
        """
        buff = event.current_buffer
        pos = buff.document.find_start_of_previous_word(count=event.arg, WORD=False)
        if pos is None:
            pos = -buff.cursor_position
        if pos:
            buff.delete_before_cursor(count=-pos)

    @kb.add("enter", filter=in_insert_mode & is_multiline)
    def _newline(event: E) -> None:
        """
        Newline (in case of multiline input.
        """
        copy_margin = event.current_buffer.autoindent and not in_paste_mode()
        event.current_buffer.newline(copy_margin=copy_margin)

    @kb.add("O", filter=vi_navigation_mode & ~is_read_only)
    def _open_above(event: E) -> None:
        """
        Open line above and enter insertion mode
        """
        editor.start_edit_command()

        copy_margin = event.current_buffer.autoindent and not in_paste_mode()
        event.current_buffer.insert_line_above(copy_margin=copy_margin)
        event.app.vi_state.input_mode = InputMode.INSERT

    @kb.add("o", filter=vi_navigation_mode & ~is_read_only)
    def _open_below(event: E) -> None:
        """
        Open line below and enter insertion mode
        """
        editor.start_edit_command()

        copy_margin = event.current_buffer.autoindent and not in_paste_mode()
        event.current_buffer.insert_line_below(copy_margin=copy_margin)
        event.app.vi_state.input_mode = InputMode.INSERT

    @kb.add("~", filter=vi_navigation_mode)
    def _reverse_case(event: E) -> None:
        """
        Reverse case of current character and move cursor forward.
        """
        editor.start_edit_command()

        buffer = event.current_buffer
        c = buffer.document.current_char

        if c is not None and c != "\n":
            buffer.insert_text(c.swapcase(), overwrite=True)

        editor.finish_edit_command()

    @kb.add("g", "u", "u", filter=vi_navigation_mode & ~is_read_only)
    def _lowercase_line(event: E) -> None:
        """
        Lowercase current line.
        """
        editor.start_edit_command()

        buff = event.current_buffer
        buff.transform_current_line(lambda s: s.lower())

        editor.finish_edit_command()

    @kb.add("g", "U", "U", filter=vi_navigation_mode & ~is_read_only)
    def _uppercase_line(event: E) -> None:
        """
        Uppercase current line.
        """
        editor.start_edit_command()

        buff = event.current_buffer
        buff.transform_current_line(lambda s: s.upper())

        editor.finish_edit_command()

    @kb.add("Z", "Z", filter=in_navigation_mode)
    def _(event):
        """
        Write and quit.
        """
        write_and_quit(editor, None)
        editor.sync_with_prompt_toolkit()

    @kb.add("Z", "Q", filter=in_navigation_mode)
    def _(event):
        """
        Quit and discard changes.
        """
        quit(editor, force=True)
        editor.sync_with_prompt_toolkit()

    @kb.add("c-z", filter=in_navigation_mode)
    def _(event):
        """
        Suspend process to background.
        """
        event.app.suspend_to_background()

    @kb.add("c-r", filter=in_navigation_mode, save_before=(lambda e: False))
    def redo(event):
        """
        Redo.
        """
        event.app.current_buffer.redo()

    @kb.add(":", filter=in_navigation_mode)
    def enter_command_mode(event):
        """
        Entering command mode.
        """
        editor.enter_command_mode()

    @kb.add("tab", filter=vi_insert_mode)
    def tab_indent(event):
        """
        indent by tab key
        """
        b = event.app.current_buffer
        if hasattr(b, "expand_tab") and b.expand_tab:
            # Use visual column width to correctly handle wide characters (CJK etc.)
            text_before = b.document.text_before_cursor
            line_before = text_before.split("\n")[-1]
            vis_col = sum(
                2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
                for ch in line_before
            )
            col_mod = vis_col % b.shiftwidth
            spaces = b.shiftwidth - col_mod if col_mod else b.shiftwidth
            b.insert_text(" " * spaces)
        else:
            b.insert_text("\t")

    @kb.add("escape", filter=has_focus(editor.command_buffer))
    @kb.add("c-c", filter=has_focus(editor.command_buffer))
    @kb.add(
        "backspace",
        filter=has_focus(editor.command_buffer)
        & Condition(lambda: editor.command_buffer.text == ""),
    )
    def leave_command_mode(event):
        """
        Leaving command mode.
        """
        editor.leave_command_mode()

    @kb.add("c-w", "c-w", filter=in_navigation_mode)
    def focus_next_window(event):
        editor.window_arrangement.cycle_focus()
        editor.sync_with_prompt_toolkit()

    @kb.add("c-w", "n", filter=in_navigation_mode)
    def horizontal_split(event):
        """
        Split horizontally.
        """
        editor.window_arrangement.hsplit(None)
        editor.sync_with_prompt_toolkit()

    @kb.add("c-w", "v", filter=in_navigation_mode)
    def vertical_split(event):
        """
        Split vertically.
        """
        editor.window_arrangement.vsplit(None)
        editor.sync_with_prompt_toolkit()

    @kb.add("g", "t", filter=in_navigation_mode)
    def focus_next_tab(event):
        editor.window_arrangement.go_to_next_tab()
        editor.sync_with_prompt_toolkit()

    @kb.add("g", "T", filter=in_navigation_mode)
    def focus_previous_tab(event):
        editor.window_arrangement.go_to_previous_tab()
        editor.sync_with_prompt_toolkit()

    @kb.add("f1")
    def show_help(event):
        editor.show_help()

    def _nth_line(event, number):
        buf = event.current_buffer
        current_line = buf.document.cursor_position_row + 1
        count = number - buf.document.cursor_position_row - 1
        if count != 0:
            # Save current position as previous jump mark before moving.
            editor.current_editor_buffer.buffer.mark["'"] = current_line
        if count > 0:
            buf.auto_down(count=count, go_to_start_of_line_if_history_changes=True)
        elif count < 0:
            buf.auto_up(count=-count, go_to_start_of_line_if_history_changes=True)

    @kb.add("G", filter=vi_navigation_mode)
    def to_nth_line(event):
        if event._arg is None:
            # G without line number, move to last line
            _nth_line(event, event.current_buffer.document.line_count)
        else:
            _nth_line(event, event.arg)

    for c in "abcdefghijklmnopqrstuvwxyz":

        @kb.add("m", c, filter=vi_navigation_mode)
        def mark(event):
            editor.current_editor_buffer.buffer.mark[event.key_sequence[1].data] = (
                event.current_buffer.document.cursor_position_row + 1
            )

        @kb.add("'", c, filter=vi_navigation_mode)
        def jump(event):
            k = event.key_sequence[1].data
            v = editor.current_editor_buffer.buffer.mark.get(k)
            if v:
                _nth_line(event, v)

    @kb.add("'", "'", filter=vi_navigation_mode)
    def jump_to_previous(event):
        """
        '' : jump to the line before the last jump.
        """
        v = editor.current_editor_buffer.buffer.mark.get("'")
        if v:
            _nth_line(event, v)

    @kb.add(".", filter=vi_navigation_mode)
    def dot(event):
        editor.replay_edit_command()

    # ** In explorer mode **

    @Condition
    def in_file_explorer_mode():
        return bool(
            editor.current_editor_buffer
            and editor.current_editor_buffer.in_file_explorer_mode
        )

    @kb.add("enter", filter=in_file_explorer_mode)
    def open_path(event):
        """
        Open file/directory in file explorer mode.
        """
        name_under_cursor = event.current_buffer.document.current_line
        new_path = os.path.normpath(
            os.path.join(editor.current_editor_buffer.location, name_under_cursor)
        )

        editor.window_arrangement.open_buffer(new_path, show_in_current_window=True)
        editor.sync_with_prompt_toolkit()

    @kb.add("-", filter=in_file_explorer_mode)
    def to_parent_directory(event):
        new_path = os.path.normpath(
            os.path.join(editor.current_editor_buffer.location, "..")
        )

        editor.window_arrangement.open_buffer(new_path, show_in_current_window=True)
        editor.sync_with_prompt_toolkit()

    @kb.add(Keys.Any, filter=vi_replace_mode)
    def _insert_text(event: E) -> None:
        """
        Insert data at cursor position.
        """
        event.app.key_processor._editor.start_edit_command(event)
        editor.append_edit_command(event.key_sequence[0])
        event.current_buffer.insert_text(event.data, overwrite=True)
        editor.finish_edit_command()

    @kb.add(Keys.Any, filter=vi_replace_single_mode)
    def _replace_single(event: E) -> None:
        """
        Replace single character at cursor position.
        """
        editor.append_edit_command(event.key_sequence[0])

        event.current_buffer.insert_text(event.data, overwrite=True)
        event.current_buffer.cursor_position -= 1
        event.app.vi_state.input_mode = InputMode.NAVIGATION

        editor.finish_edit_command()

    #
    # *** Operators ***
    #

    @text_object("w", no_move_handler=True)
    def _word_forward(event: E) -> TextObject:
        """
        'word' forward. 'cw', 'dw': Delete/change one word.
        """
        document = event.current_buffer.document
        operator_key = _operator_key(event)
        if document.current_char in ("\n", ""):
            if operator_key == "c":
                return TextObject(0)
            return None

        text = document.text
        pos = document.cursor_position
        count = event.arg or 1
        new_pos = w_forward(text, pos, count=count)

        # On whitespace, cw/cW changes only the whitespace, like Vim.
        if operator_key == "c" and document.current_char.isspace():
            end = pos
            while end < len(text) and text[end] != "\n" and text[end].isspace():
                end += 1
            return TextObject(end - pos)

        # cw: behaves like ce (stop at end of word, not beginning of next)
        if operator_key == "c":
            if count == 1 and (
                pos + 1 >= len(text)
                or _char_class(text[pos], False) != _char_class(text[pos + 1], False)
            ):
                end = pos
            else:
                end = e_forward(text, pos, count=count)
            return TextObject(end - pos, type=TextObjectType.INCLUSIVE)

        end = new_pos - pos
        if (
            operator_key == "d"
            and new_pos == len(text) - 1
            and "\n" not in text[pos:new_pos]
        ):
            end = len(text) - pos

        # dw: remove word and trailing spaces on the same line
        if operator_key == "d":
            c = document._get_char_relative_to_cursor(end)
            while c != "\n" and c.isspace():
                end += 1
                c = document._get_char_relative_to_cursor(end)

        return TextObject(end)

    @text_object("W", no_move_handler=True)
    def _WORD_forward(event: E) -> TextObject:
        """
        'WORD' forward. 'cW', 'dW': Delete/change one WORD.
        """
        document = event.current_buffer.document
        operator_key = _operator_key(event)
        if document.current_char in ("\n", ""):
            if operator_key == "c":
                return TextObject(0)
            return None

        text = document.text
        pos = document.cursor_position
        count = event.arg or 1
        new_pos = w_forward(text, pos, count=count, big_word=True)

        # cW: behaves like cE
        if operator_key == "c" and document.current_char.isspace():
            end = pos
            while end < len(text) and text[end] != "\n" and text[end].isspace():
                end += 1
            return TextObject(end - pos)

        if operator_key == "c":
            if count == 1 and (
                pos + 1 >= len(text)
                or _char_class(text[pos], True) != _char_class(text[pos + 1], True)
            ):
                end = pos
            else:
                end = e_forward(text, pos, count=count, big_word=True)
            return TextObject(end - pos, type=TextObjectType.INCLUSIVE)

        end = new_pos - pos
        if (
            operator_key == "d"
            and new_pos == len(text) - 1
            and "\n" not in text[pos:new_pos]
        ):
            end = len(text) - pos

        # dW: remove WORD and trailing spaces on the same line
        if operator_key == "d":
            c = document._get_char_relative_to_cursor(end)
            while c != "\n" and c.isspace():
                end += 1
                c = document._get_char_relative_to_cursor(end)

        return TextObject(end)

    @kb.add("w", filter=in_navigation_mode)
    def _w_move(event: E) -> None:
        """Move cursor: word forward."""
        buf = event.current_buffer
        text = buf.document.text
        pos = buf.document.cursor_position
        buf.cursor_position = w_forward(text, pos, count=event.arg or 1)

    @kb.add("w", filter=vi_selection_mode)
    def _w_selection(event: E) -> None:
        """Move cursor in selection mode: word forward."""
        buf = event.current_buffer
        text = buf.document.text
        pos = buf.document.cursor_position
        buf.cursor_position = w_forward(text, pos, count=event.arg or 1)

    @kb.add("W", filter=in_navigation_mode)
    def _W_move(event: E) -> None:
        """Move cursor: WORD forward."""
        buf = event.current_buffer
        text = buf.document.text
        pos = buf.document.cursor_position
        buf.cursor_position = w_forward(
            text, pos, count=event.arg or 1, big_word=True
        )

    @kb.add("W", filter=vi_selection_mode)
    def _W_selection(event: E) -> None:
        """Move cursor in selection mode: WORD forward."""
        buf = event.current_buffer
        text = buf.document.text
        pos = buf.document.cursor_position
        buf.cursor_position = w_forward(
            text, pos, count=event.arg or 1, big_word=True
        )

    @text_object("b")
    def _word_backward(event: E) -> TextObject:
        """'b': Move one word backward."""
        text = event.current_buffer.document.text
        pos = event.current_buffer.document.cursor_position
        new_pos = b_backward(text, pos, count=event.arg or 1)
        return TextObject(new_pos - pos)

    @text_object("B")
    def _WORD_backward(event: E) -> TextObject:
        """'B': Move one WORD backward."""
        text = event.current_buffer.document.text
        pos = event.current_buffer.document.cursor_position
        new_pos = b_backward(
            text, pos, count=event.arg or 1, big_word=True
        )
        return TextObject(new_pos - pos)

    @text_object("e")
    def _end_of_word(event: E) -> TextObject:
        """'e': End of word."""
        text = event.current_buffer.document.text
        pos = event.current_buffer.document.cursor_position
        new_pos = e_forward(text, pos, count=event.arg or 1)
        return TextObject(new_pos - pos, type=TextObjectType.INCLUSIVE)

    @text_object("E")
    def _end_of_WORD(event: E) -> TextObject:
        """'E': End of WORD."""
        text = event.current_buffer.document.text
        pos = event.current_buffer.document.cursor_position
        new_pos = e_forward(
            text, pos, count=event.arg or 1, big_word=True
        )
        return TextObject(new_pos - pos, type=TextObjectType.INCLUSIVE)

    @text_object("$", no_move_handler=True)
    def _dollar(event: E) -> TextObject:
        """Delete/change through the end of one or more lines."""
        buff = event.current_buffer
        count = int(event.arg or 1)
        row = buff.document.cursor_position_row
        target_row = min(row + count - 1, len(buff.document.lines) - 1)
        line_start = buff.document.translate_row_col_to_index(target_row, 0)
        line_end = line_start + len(buff.document.lines[target_row])
        text_object = TextObject(
            line_end - buff.cursor_position,
            type=TextObjectType.EXCLUSIVE,
        )
        text_object._line_end_count = count
        return text_object

    @text_object("f", Keys.Any)
    def _find_next_occurrence(event: E) -> TextObject:
        """
        Go to next occurrence of character. Typing 'fx' will move the
        cursor to the next occurrence of character. 'x'.
        """
        event.app.vi_state.last_character_find = CharacterFind(event.data, False)
        match = event.current_buffer.document.find(
            event.data, in_current_line=True, count=event.arg
        )
        if match:
            return TextObject(match, type=TextObjectType.INCLUSIVE)
        else:
            return None

    @text_object("F", Keys.Any)
    def _find_previous_occurrence(event: E) -> TextObject:
        """
        Go to previous occurrence of character. Typing 'Fx' will move the
        cursor to the previous occurrence of character. 'x'.
        """
        event.app.vi_state.last_character_find = CharacterFind(event.data, True)
        match = event.current_buffer.document.find_backwards(
            event.data, in_current_line=True, count=event.arg
        )
        if match:
            return TextObject(match)
        return None

    @text_object("t", Keys.Any)
    def _t(event: E) -> TextObject:
        """
        Move right to the next occurrence of c, then one char backward.
        """
        event.app.vi_state.last_character_find = CharacterFind(event.data, False)
        match = event.current_buffer.document.find(
            event.data, in_current_line=True, count=event.arg
        )
        if match:
            return TextObject(match - 1, type=TextObjectType.INCLUSIVE)
        return None

    @text_object("T", Keys.Any)
    def _T(event: E) -> TextObject:
        """
        Move left to the previous occurrence of c, then one char forward.
        """
        event.app.vi_state.last_character_find = CharacterFind(event.data, True)
        match = event.current_buffer.document.find_backwards(
            event.data, in_current_line=True, count=event.arg
        )
        if match:
            return TextObject(match + 1)
        return None

    @text_object("y", no_move_handler=True, no_selection_handler=True)
    def _yank_line_text_object(event: E) -> TextObject:
        """
        'y' as text object: current line(s).
        Used by '"a3yy' (register + operator "ay" + count + text object "y").
        e.g. "a3yy yanks 3 lines to register a.
        """
        count = event.arg or 1
        if count <= 1:
            return TextObject(0, type=TextObjectType.LINEWISE)
        return TextObject(
            event.current_buffer.document.get_cursor_down_position(count=count - 1),
            type=TextObjectType.LINEWISE,
        )

    return kb
