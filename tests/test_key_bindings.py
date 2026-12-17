from prompt_toolkit.application.current import set_app
from prompt_toolkit.key_binding.key_bindings import Binding
from prompt_toolkit.key_binding.key_processor import KeyPressEvent, KeyPress
from prompt_toolkit.key_binding.vi_state import InputMode


def setup_test_editor(editor, editor_buffer, text):
    editor.window_arrangement._add_editor_buffer(editor_buffer)
    editor_buffer.buffer.text = text
    editor.sync_with_prompt_toolkit()
    return editor.key_bindings


def test_change_current_line_single(editor, editor_buffer):
    kb = setup_test_editor(editor, editor_buffer, "    hello world\nline 2\n")
    editor_buffer.buffer.cursor_position = 0

    with set_app(editor.application):
        binding = next(b for b in kb.bindings if b.keys == ("c", "c"))
        event = KeyPressEvent(
            key_processor_ref=lambda: editor.key_processor,
            arg=1,
            key_sequence=[KeyPress("c"), KeyPress("c")],
            previous_key_sequence=[],
            is_repeat=False,
        )
        binding.call(event)

    # Indentation preserved, content cleared on line 1, cursor at indent
    assert editor_buffer.buffer.text == "    \nline 2\n"
    assert editor_buffer.buffer.cursor_position == 4
    assert editor.application.vi_state.input_mode == InputMode.INSERT
    assert editor.application.clipboard.get_data().text == "    hello world"


def test_change_current_line_with_count(editor, editor_buffer):
    kb = setup_test_editor(editor, editor_buffer, "  first line\n  second line\nthird line\n")
    editor_buffer.buffer.cursor_position = 0

    with set_app(editor.application):
        binding = next(b for b in kb.bindings if b.keys == ("c", "c"))
        event = KeyPressEvent(
            key_processor_ref=lambda: editor.key_processor,
            arg=2,
            key_sequence=[KeyPress("c"), KeyPress("c")],
            previous_key_sequence=[],
            is_repeat=False,
        )
        binding.call(event)

    # First 2 lines replaced with single indented line
    assert editor_buffer.buffer.text == "  \nthird line\n"
    assert editor_buffer.buffer.cursor_position == 2
    assert editor.application.vi_state.input_mode == InputMode.INSERT
    assert editor.application.clipboard.get_data().text == "  first line\n  second line"


def test_delete_operator_uses_single_undo_step(editor, editor_buffer):
    setup_test_editor(editor, editor_buffer, "hello world")
    editor_buffer.buffer.cursor_position = 0
    editor.application.vi_state.input_mode = InputMode.NAVIGATION
    editor.application.key_processor._start_timeout = lambda: None

    with set_app(editor.application):
        editor.application.key_processor.feed_multiple(
            [KeyPress("d"), KeyPress("w")]
        )
        editor.application.key_processor.process_keys()

        assert editor_buffer.buffer.text == "world"
        editor_buffer.buffer.undo()

    assert editor_buffer.buffer.text == "hello world"


def test_key_processor_preserves_repeat_state(editor, editor_buffer):
    setup_test_editor(editor, editor_buffer, "text")
    repeat_states = []
    binding = Binding(
        ("x",),
        handler=lambda event: repeat_states.append(event.is_repeat),
    )

    with set_app(editor.application):
        editor.application.key_processor._call_handler(binding, [KeyPress("x")])
        editor.application.key_processor._call_handler(binding, [KeyPress("x")])

    assert repeat_states == [False, True]
