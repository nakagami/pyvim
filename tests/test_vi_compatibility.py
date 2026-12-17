import pytest

from prompt_toolkit.application.current import set_app
from prompt_toolkit.clipboard import ClipboardData
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.keys import Keys
from prompt_toolkit.selection import SelectionType


def run_keys(editor, editor_buffer, text, keys, cursor=0):
    if editor_buffer not in editor.window_arrangement.editor_buffers:
        editor.window_arrangement._add_editor_buffer(editor_buffer)
    editor_buffer.buffer.completer = None
    editor_buffer.buffer.text = text
    editor_buffer.buffer.cursor_position = cursor
    editor.sync_with_prompt_toolkit()
    editor.application.vi_state.input_mode = InputMode.NAVIGATION
    editor.application.key_processor._start_timeout = lambda: None
    presses = [
        KeyPress(key, data=key if isinstance(key, str) else "")
        for key in keys
    ]
    with set_app(editor.application):
        editor.application.key_processor.feed_multiple(presses)
        editor.application.key_processor.process_keys()
    return editor_buffer.buffer


def test_dot_repeat_preserves_operator_counts(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one two three four five",
        ["c", "2", "w", "X", Keys.Escape, "."],
    )

    assert buffer.text == "X five"


def test_undo_walks_back_through_multiple_edit_commands(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abc",
        ["i", "X", Keys.Escape, "a", "Y", Keys.Escape, "u", "u"],
    )

    assert buffer.text == "abc"


@pytest.mark.parametrize(
    ("keys", "text", "expected"),
    [
        ([">", ">"], "x\ny", "    x\ny"),
        (["g", "~", "~"], "abc\ndef", "ABC\ndef"),
        (["v", "l", "U"], "ab cd", "AB cd"),
        (["v", "l", "d"], "abc\ndef", "c\ndef"),
    ],
)
def test_each_normal_or_visual_edit_has_one_undo_step(
    editor, editor_buffer, keys, text, expected
):
    buffer = run_keys(editor, editor_buffer, text, keys)
    assert buffer.text == expected

    with set_app(editor.application):
        buffer.undo()

    assert buffer.text == text


@pytest.mark.parametrize(
    ("keys", "text", "expected", "command"),
    [
        (["g", "U", "w"], "one two", "ONE two", ["g", "U", "w"]),
        (["g", "u", "w"], "ONE two", "one two", ["g", "u", "w"]),
        (["g", "~", "w"], "one two", "ONE two", ["g", "~", "w"]),
        ([">", "j"], "one\ntwo", "    one\n    two", [">", "j"]),
        (["<", "j"], "    one\n    two", "one\ntwo", ["<", "j"]),
    ],
)
def test_builtin_operator_finishes_and_records_once(
    editor, editor_buffer, keys, text, expected, command
):
    buffer = run_keys(editor, editor_buffer, text, keys)

    assert buffer.text == expected
    assert not editor._in_edit_command
    assert [key.data for key in editor._last_edit_command] == command
    assert getattr(editor.application.vi_state, "operator_event", None) is None
    assert getattr(editor.application.vi_state, "operator_func", None) is None

    with set_app(editor.application):
        buffer.undo()

    assert buffer.text == text


def test_builtin_operator_dot_replays_before_following_motion(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one two three",
        ["g", "U", "w", ".", "w"],
    )

    assert buffer.text == "ONE TWO three"


@pytest.mark.parametrize(
    ("keys", "text", "expected", "register_text"),
    [
        (
            ['"', "a", "2", "d", "d"],
            "a\nb\nc\nd",
            "c\nd",
            "a\nb",
        ),
        (
            ['"', "a", "2", "c", "c", "X", Keys.Escape],
            "a\nb\nc\nd",
            "X\nc\nd",
            "a\nb",
        ),
        (
            ['"', "a", "2", "y", "y"],
            "a\nb\nc\nd",
            "a\nb\nc\nd",
            "a\nb",
        ),
        (
            ["2", '"', "a", "d", "d"],
            "a\nb\nc\nd",
            "c\nd",
            "a\nb",
        ),
    ],
)
def test_register_prefixes_support_counts_and_line_operators(
    editor, editor_buffer, keys, text, expected, register_text
):
    buffer = run_keys(editor, editor_buffer, text, keys)

    assert buffer.text == expected
    assert (
        editor.application.vi_state.named_registers["a"].text == register_text
    )
    assert editor.application.clipboard.get_data().text == register_text


def test_register_prefix_supports_direct_commands(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abcdef",
        ['"', "a", "2", "x"],
    )

    assert buffer.text == "cdef"
    assert editor.application.vi_state.named_registers["a"].text == "ab"
    assert editor.application.clipboard.get_data().text == "ab"


def test_register_prefix_supports_counted_paste(editor, editor_buffer):
    editor.application.vi_state.named_registers["a"] = ClipboardData(
        "Q", SelectionType.CHARACTERS
    )
    buffer = run_keys(
        editor,
        editor_buffer,
        "X",
        ["2", '"', "a", "p"],
    )

    assert buffer.text == "XQQ"


def test_dot_repeats_counted_registered_line_operator(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "a\nb\nc\nd\ne",
        ['"', "a", "2", "d", "d", "."],
    )

    assert buffer.text == "e"


def test_register_prefix_applies_to_one_operator_only(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "a\nb\nc\nd",
        ['"', "a", "d", "d", "d", "d"],
    )

    assert buffer.text == "c\nd"
    assert editor.application.vi_state.named_registers["a"].text == "a"
    assert editor.application.clipboard.get_data().text == "b"


@pytest.mark.parametrize(
    ("keys", "text", "cursor", "expected_row"),
    [
        (["y", "y"], "one\ntwo", 1, 0),
        (["y", "k"], "one\ntwo", len("one\n") + 1, 0),
        (["y", "$"], "one\ntwo", 1, 0),
        (['"', "a", "y", "y"], "one\ntwo", 1, 0),
    ],
)
def test_linewise_yank_preserves_column_and_moves_to_range_start(
    editor, editor_buffer, keys, text, cursor, expected_row
):
    buffer = run_keys(editor, editor_buffer, text, keys, cursor=cursor)

    assert buffer.cursor_position == expected_row * (len("one") + 1) + 1


def test_linewise_yank_preserves_register_and_column(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one\ntwo",
        ['"', "a", "y", "y"],
        cursor=1,
    )

    assert buffer.cursor_position == 1
    assert editor.application.vi_state.named_registers["a"].text == "one"


@pytest.mark.parametrize(
    "keys",
    [
        ["i", "X", Keys.Escape, "y", "w", "."],
        ["i", "X", Keys.Escape, '"', "a", "y", "y", "."],
    ],
)
def test_yank_does_not_replace_previous_dot_command(editor, editor_buffer, keys):
    buffer = run_keys(editor, editor_buffer, "abc def", keys)

    assert buffer.text == "XXabc def"


def test_registered_line_operators_record_operator_once_and_dot_in_order(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one\ntwo\nthree",
        ['"', "a", "d", "d", ".", "w"],
    )

    assert buffer.text == "three"
    assert [key.data for key in editor._last_edit_command] == [
        '"',
        "a",
        "d",
        "d",
    ]


def test_registered_change_line_records_operator_once(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one\ntwo",
        ['"', "a", "c", "c", "X", Keys.Escape],
    )

    assert buffer.text == "X\ntwo"
    assert [key.data for key in editor._last_edit_command] == [
        '"',
        "a",
        "c",
        "c",
        "X",
        Keys.Escape,
    ]


def test_linewise_change_leaves_one_empty_replacement_line(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "first\nsecond",
        ["c", "c"],
        cursor=len("first\n"),
    )

    assert buffer.text == "first\n"
    assert buffer.cursor_position == len("first\n")
    assert buffer.document.current_line == ""
    assert editor.application.vi_state.input_mode == InputMode.INSERT


def test_zero_width_delete_motion_is_a_noop(editor, editor_buffer):
    buffer = run_keys(editor, editor_buffer, "abc def", ["d", "0"])

    assert buffer.text == "abc def"
    assert editor.application.vi_state.input_mode == InputMode.NAVIGATION
    assert not editor._in_edit_command


@pytest.mark.parametrize(
    ("text", "keys", "cursor", "expected"),
    [
        ("abc", ["c", "0", "X", Keys.Escape], 0, "Xabc"),
        ("\nabc", ["c", "w", "X", Keys.Escape], 0, "X\nabc"),
        ("\nabc", ["c", "W", "X", Keys.Escape], 0, "X\nabc"),
        ("\nabc", ["c", "$", "X", Keys.Escape], 0, "X\nabc"),
    ],
)
def test_zero_width_change_enters_insert_mode(
    editor, editor_buffer, text, keys, cursor, expected
):
    buffer = run_keys(editor, editor_buffer, text, keys, cursor=cursor)

    assert buffer.text == expected
    assert editor.application.vi_state.input_mode == InputMode.NAVIGATION
    assert not editor._in_edit_command


def test_zero_width_change_is_insert_mode_before_text_is_typed(
    editor, editor_buffer
):
    buffer = run_keys(editor, editor_buffer, "\nabc", ["c", "w"], cursor=0)

    assert buffer.text == "\nabc"
    assert editor.application.vi_state.input_mode == InputMode.INSERT


@pytest.mark.parametrize("motion", ["w", "W", "0", "$"])
def test_delete_zero_width_motion_on_empty_line_is_a_noop(
    editor, editor_buffer, motion
):
    buffer = run_keys(editor, editor_buffer, "\nabc", ["d", motion])

    assert buffer.text == "\nabc"
    assert editor.application.vi_state.input_mode == InputMode.NAVIGATION
    assert not editor._in_edit_command


@pytest.mark.parametrize("operator", ["d", "c"])
def test_unmatched_find_operator_motion_is_a_noop(
    editor, editor_buffer, operator
):
    buffer = run_keys(editor, editor_buffer, "abc def", [operator, "t", "a"])

    assert buffer.text == "abc def"
    assert not editor._in_edit_command


def test_linewise_delete_at_final_line_removes_newline_correctly(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "first\nlast\n",
        ["d", "d"],
        cursor=len("first\n"),
    )

    assert buffer.text == "first\n"
    assert buffer.cursor_position == 0


@pytest.mark.parametrize(
    ("keys", "cursor", "expected_text", "register_text"),
    [
        (["d", "j"], 0, "xyz", "abc\n"),
        (["d", "g", "g"], 4, "xyz", "abc\n"),
        (["y", "j"], 0, "abc\n\nxyz", "abc\n"),
        (["c", "j", "X", Keys.Escape], 0, "X\nxyz", "abc\n"),
    ],
)
def test_linewise_operator_includes_blank_end_row(
    editor, editor_buffer, keys, cursor, expected_text, register_text
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abc\n\nxyz",
        keys,
        cursor=cursor,
    )

    assert buffer.text == expected_text
    assert editor.application.clipboard.get_data().text == register_text


@pytest.mark.parametrize("operator", ["d", "D"])
def test_word_delete_does_not_cross_into_single_character_line(
    editor, editor_buffer, operator
):
    keys = ["d", "w"] if operator == "d" else ["D"]
    buffer = run_keys(
        editor,
        editor_buffer,
        "foo bar\nx",
        keys,
        cursor=4,
    )

    assert buffer.text == ("foo \nx" if operator == "d" else "foo \nx")
    assert editor.application.clipboard.get_data().text == (
        "bar" if operator == "d" else "bar"
    )


@pytest.mark.parametrize(
    ("keys", "expected", "register_text"),
    [
        (["D"], "one\nt\nthree", None),
        (["C", "X", Keys.Escape], "one\ntX\nthree", None),
        (['"', "a", "D"], "one\nt\nthree", "wo"),
        (['"', "a", "C", "X", Keys.Escape], "one\ntX\nthree", "wo"),
    ],
)
def test_line_end_operator_preserves_lines_above_cursor(
    editor, editor_buffer, keys, expected, register_text
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one\ntwo\nthree",
        keys,
        cursor=len("one\n") + 1,
    )

    assert buffer.text == expected
    if register_text is not None:
        assert (
            editor.application.vi_state.named_registers["a"].text
            == register_text
        )


def test_delete_to_line_end_on_empty_line_is_a_noop(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one\n\nthree",
        ["D"],
        cursor=len("one\n"),
    )

    assert buffer.text == "one\n\nthree"
    assert editor.application.vi_state.input_mode == InputMode.NAVIGATION
    assert not editor._in_edit_command


def test_change_empty_line_does_not_delete_following_lines(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one\n\nthree",
        ["C", "X", Keys.Escape],
        cursor=len("one\n"),
    )

    assert buffer.text == "one\nX\nthree"


@pytest.mark.parametrize(
    ("keys", "expected", "register_text"),
    [
        (["2", "D"], "one\nt\nfour", None),
        (["2", "C", "X", Keys.Escape], "one\ntX\nfour", None),
        (['"', "a", "2", "D"], "one\nt\nfour", "wo\nthree"),
        (
            ['"', "a", "2", "C", "X", Keys.Escape],
            "one\ntX\nfour",
            "wo\nthree",
        ),
    ],
)
def test_counted_line_end_operator_preserves_prefix_and_register(
    editor, editor_buffer, keys, expected, register_text
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one\ntwo\nthree\nfour",
        keys,
        cursor=len("one\n") + 1,
    )

    assert buffer.text == expected
    if register_text is not None:
        assert (
            editor.application.vi_state.named_registers["a"].text
            == register_text
        )


def test_visual_line_selection_includes_active_end_line(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one\ntwo\nthree",
        ["V", "j", "d"],
    )

    assert buffer.text == "three"
    assert editor.application.clipboard.get_data().text == "one\ntwo"


def test_visual_operator_dot_replays_the_visual_range_once(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abc def ghi",
        ["v", "l", "d", "."],
    )

    assert buffer.text == "def ghi"
    assert [key.data for key in editor._last_edit_command] == ["v", "l", "d"]


def test_visual_change_dot_replays_selection_and_inserted_text(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abc def ghi",
        ["v", "l", "c", "X", Keys.Escape, "."],
    )

    assert buffer.text == "X def ghi"


def test_backward_visual_line_dot_replays_forward_selection_size(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "a\nb\nc\nd\ne\nf",
        ["V", "k", "d", "."],
        cursor=len("a\nb\n"),
    )

    assert buffer.text == "a\nf"
    assert [key.data for key in editor._last_edit_command] == [
        "V",
        "j",
        "d",
    ]


def test_backward_visual_character_dot_replays_forward_selection_size(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abcdef",
        ["v", "h", "h", "d", "."],
        cursor=2,
    )

    assert buffer.text == ""
    assert [key.data for key in editor._last_edit_command] == [
        "v",
        "l",
        "l",
        "d",
    ]


@pytest.mark.parametrize(
    "keys",
    [
        ['"', "a", Keys.Escape],
        ['"', "a", "d", Keys.Escape],
    ],
)
def test_escape_clears_pending_register_and_operator_state(
    editor, editor_buffer, keys
):
    run_keys(editor, editor_buffer, "abc", keys)
    vi_state = editor.application.vi_state

    assert editor._pending_register is None
    assert editor._pending_register_keys == []
    assert editor._pending_register_count == []
    assert editor._pending_register_operator is None
    assert not editor._in_edit_command
    assert getattr(vi_state, "operator_func", None) is None
    assert getattr(vi_state, "operator_event", None) is None
    assert getattr(vi_state, "operator_register", None) is None
    assert getattr(vi_state, "operator_arg", None) is None


def test_cancelled_operator_does_not_replace_last_repeatable_edit(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abc def",
        ["i", "X", Keys.Escape, "d", Keys.Escape, "."],
    )

    assert buffer.text == "XXabc def"


def test_s_on_empty_line_does_not_delete_newline_or_register(
    editor, editor_buffer
):
    editor.application.vi_state.named_registers["a"] = ClipboardData(
        "old", SelectionType.CHARACTERS
    )
    buffer = run_keys(
        editor,
        editor_buffer,
        "abc\n\nxyz",
        ['"', "a", "s", "X", Keys.Escape],
        cursor=len("abc\n"),
    )

    assert buffer.text == "abc\nX\nxyz"
    assert editor.application.vi_state.named_registers["a"].text == "old"


@pytest.mark.parametrize(
    ("keys", "expected", "register_text"),
    [
        (["s", "X", Keys.Escape], "abX", None),
        (['"', "a", "s", "X", Keys.Escape], "abX", "c"),
    ],
)
def test_s_at_eol_preserves_line_and_stores_only_deleted_character(
    editor, editor_buffer, keys, expected, register_text
):
    buffer = run_keys(editor, editor_buffer, "abc", keys, cursor=2)

    assert buffer.text == expected
    if register_text:
        assert (
            editor.application.vi_state.named_registers["a"].text
            == register_text
        )


@pytest.mark.parametrize("character", ["C", "D"])
def test_capital_insert_characters_are_recorded_for_dot(
    editor, editor_buffer, character
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abc",
        ["i", character, Keys.Escape, "."],
    )

    assert buffer.text == character * 2 + "abc"


def test_S_dot_replays_without_a_doubled_S(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "abc",
        ["S", "X", Keys.Escape, "."],
    )

    assert buffer.text == "X"
    assert [key.data for key in editor._last_edit_command] == [
        "S",
        "X",
        Keys.Escape,
    ]


@pytest.mark.parametrize(
    ("text", "cursor", "keys", "expected"),
    [
        ("word next", 3, ["c", "w", "X", Keys.Escape], "worX next"),
        ("word next", 4, ["c", "w", "X", Keys.Escape], "wordXnext"),
        ("word next", 3, ["c", "W", "X", Keys.Escape], "worX next"),
        ("word next", 4, ["c", "W", "X", Keys.Escape], "wordXnext"),
    ],
)
def test_change_word_matches_vim_at_word_end_and_whitespace(
    editor, editor_buffer, text, cursor, keys, expected
):
    buffer = run_keys(editor, editor_buffer, text, keys, cursor=cursor)

    assert buffer.text == expected


def test_register_prefixed_change_uses_final_operator_key(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "word next",
        ['"', "a", "c", "w", "w", Keys.Escape],
        cursor=3,
    )

    assert buffer.text == "worw next"
    assert editor.application.vi_state.named_registers["a"].text == "d"


def test_register_prefixed_delete_uses_final_operator_key(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "word next",
        ['"', "a", "d", "w"],
    )

    assert buffer.text == "next"
    assert editor.application.vi_state.named_registers["a"].text == "word "


@pytest.mark.parametrize(
    ("keys", "expected", "yanked"),
    [
        ([Keys.ControlV, "l", "j", "d"], "cd\ngh\nijkl", "ab\nef"),
        (["v", "i", "w", "y"], "abc def", "abc"),
        (["v", "a", "w", "y"], "abc def", "abc "),
    ],
)
def test_visual_block_and_word_selections_are_inclusive(
    editor, editor_buffer, keys, expected, yanked
):
    text = "abcd\nefgh\nijkl" if keys[0] == Keys.ControlV else "abc def"
    buffer = run_keys(editor, editor_buffer, text, keys)

    assert buffer.text == expected
    assert editor.application.clipboard.get_data().text == yanked


def test_named_register_updates_unnamed_but_black_hole_does_not(
    editor, editor_buffer
):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one two",
        ['"', "a", "d", "w"],
    )
    assert buffer.text == "two"
    assert editor.application.clipboard.get_data().text == "one "
    assert editor.application.vi_state.named_registers["a"].text == "one "

    editor.application.clipboard.set_data(
        ClipboardData("sentinel", SelectionType.CHARACTERS)
    )
    buffer = run_keys(
        editor,
        editor_buffer,
        "one two",
        ['"', "_", "d", "w"],
    )
    assert buffer.text == "two"
    assert editor.application.clipboard.get_data().text == "sentinel"
    assert "_" not in editor.application.vi_state.named_registers


def test_yank_moves_cursor_to_range_start(editor, editor_buffer):
    buffer = run_keys(
        editor,
        editor_buffer,
        "one two",
        ["y", "b"],
        cursor=4,
    )

    assert editor.application.clipboard.get_data().text == "one "
    assert buffer.cursor_position == 0


@pytest.mark.parametrize(
    ("keys", "expected", "clipboard"),
    [
        (["2", "D"], "a\nghi", "bc\ndef"),
        (["2", "C", "X", Keys.Escape], "aX\nghi", "bc\ndef"),
        (["d", "2", "$"], "a\nghi", "bc\ndef"),
        (["c", "2", "$", "X", Keys.Escape], "aX\nghi", "bc\ndef"),
    ],
)
def test_line_end_counts_span_lines(
    editor, editor_buffer, keys, expected, clipboard
):
    buffer = run_keys(editor, editor_buffer, "abc\ndef\nghi", keys, cursor=1)

    assert buffer.text == expected
    assert editor.application.clipboard.get_data().text == clipboard
    assert not editor._in_edit_command
