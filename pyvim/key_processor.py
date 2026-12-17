from types import SimpleNamespace

from prompt_toolkit.keys import Keys
from prompt_toolkit.application.current import get_app
from prompt_toolkit.key_binding.key_bindings import Binding
from prompt_toolkit.key_binding.key_processor import (
    KeyProcessor,
    KeyPress,
    _Flush,
)
from prompt_toolkit.key_binding.vi_state import InputMode

from .key_bindings import get_operator_func, operator_in_selection


class VimKeyProcessor(KeyProcessor):
    def __init__(self, key_bindings, editor):
        super().__init__(key_bindings)
        self._editor = editor
        self._local_bindings = {}

    def process_keys(self) -> None:
        """
        Process all the keys in the `input_queue`.
        (To be called after `feed`.)

        Note: because of the `feed`/`process_keys` separation, it is
              possible to call `feed` from inside a key binding.
              This function keeps looping until the queue is empty.
        """
        app = get_app()

        def not_empty() -> bool:
            # When the application result is set, stop processing keys. (E.g.
            # if ENTER was received, followed by a few additional key strokes,
            # leave the other keys in the queue.)
            if app.is_done:
                # CPRResponse keys still in the queue need to be processed.
                return any(
                    key for key in self.input_queue
                    if key.key == Keys.CPRResponse
                )
            else:
                return bool(self.input_queue)

        def get_next() -> KeyPress:
            if app.is_done:
                # Only process CPR responses. Everything else is typeahead.
                cpr = [
                    key
                    for key in self.input_queue
                    if key.key == Keys.CPRResponse
                ][0]
                self.input_queue.remove(cpr)
                return cpr
            else:
                return self.input_queue.popleft()

        is_flush = False

        while not_empty():
            # Process next key.
            key_press = get_next()

            is_flush = key_press is _Flush
            is_cpr = key_press.key == Keys.CPRResponse

            if not is_flush and not is_cpr:
                self.before_key_press.fire()

            try:
                self._process_coroutine.send(key_press)
            except Exception:
                # If for some reason something goes wrong in the parser, (maybe
                # an exception was raised) restart the processor for next time.
                self.reset()
                self.empty_queue()
                raise
            if self._editor._skip_next_edit_append:
                self._editor._skip_next_edit_append = False
            elif self._editor._skip_current_edit_key:
                self._editor._skip_current_edit_key = False
                if not (
                    self._editor._last_edit_command
                    and getattr(
                        self._editor._last_edit_command[-1], "data", None
                    )
                    == key_press.data
                ):
                    self._editor.append_edit_command(key_press)
            else:
                self._editor.append_edit_command(key_press)
            if self._editor._finish_edit_command_after_key:
                self._editor.finish_edit_command()

            if not is_flush and not is_cpr:
                self.after_key_press.fire()

        # Skip timeout if the last key was flush.
        if not is_flush:
            self._start_timeout()

    def _call_handler(self, handler, key_sequence):
        handler_name = getattr(handler.handler, "__name__", "")
        custom_handler = handler.handler
        if (
            handler_name == "_operator_in_selection"
            and get_operator_func(key_sequence) is not None
        ):
            custom_handler = operator_in_selection

        local_handler = self._local_bindings.get(handler)
        if local_handler is None:
            original_save_before = handler.save_before

            def save_before(event):
                if self._editor._in_edit_command:
                    return False
                return original_save_before(event)

            local_handler = Binding(
                keys=handler.keys,
                handler=custom_handler,
                filter=handler.filter,
                eager=handler.eager,
                is_global=handler.is_global,
                save_before=save_before,
                record_in_macro=handler.record_in_macro,
            )
            self._local_bindings[handler] = local_handler
        arg = self.arg
        super()._call_handler(local_handler, key_sequence)

        if (
            handler_name == "_operator_in_navigation"
            and get_app().vi_state.operator_func is not None
        ):
            event = SimpleNamespace(key_sequence=key_sequence, arg=arg)
            get_app().vi_state.operator_event = event
            operator_func = get_operator_func(key_sequence)
            if operator_func is not None:
                get_app().vi_state.operator_func = operator_func
            if key_sequence[-1].data != "y":
                self._editor.start_edit_command(event)
        elif (
            handler_name == "_apply_operator_to_text_object"
            and self._editor._in_edit_command
            and get_app().vi_state.input_mode != InputMode.INSERT
        ):
            vi_state = get_app().vi_state
            vi_state.operator_event = None
            vi_state.operator_register = None
            self._editor._finish_edit_command_after_key = True
