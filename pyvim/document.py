import re
from prompt_toolkit.document import Document as PromptToolkitDocument
from .utils import re_finditer


__all__ = ("Document",)


class Document(PromptToolkitDocument):
    def find(
        self,
        sub: str,
        in_current_line: bool = False,
        include_current_position: bool = False,
        ignore_case: bool = False,
        count: int = 1,
    ) -> int | None:
        """
        Find `text` after the cursor, return position relative to the cursor
        position. Return `None` if nothing was found.

        :param count: Find the n-th occurrence.
        """
        assert isinstance(ignore_case, bool)

        if in_current_line:
            return super().find(
                sub,
                in_current_line,
                include_current_position,
                ignore_case,
                count,
            )

        text = self.text_after_cursor

        if not include_current_position:
            if len(text) == 0:
                # Otherwise, we would get a match for the empty string.
                return None
            else:
                text = text[1:]

        offset = len(self.text) - len(text)

        flags = re.MULTILINE
        if ignore_case:
            flags |= re.IGNORECASE

        iterator = re_finditer(sub, self.text, flags)

        try:
            matches = (match for match in iterator if match.start() >= offset)
            for i, match in enumerate(matches):
                if i + 1 == count:
                    if include_current_position:
                        return match.start() - offset
                    else:
                        return match.start() - offset + 1
        except StopIteration:
            pass
        return None

    def find_backwards(
        self,
        sub: str,
        in_current_line: bool = False,
        ignore_case: bool = False,
        count: int = 1,
    ) -> int | None:
        """
        Find `text` before the cursor, return position relative to the cursor
        position. Return `None` if nothing was found.

        :param count: Find the n-th occurrence.
        """
        if in_current_line:
            return super().find_backwards(
                sub, in_current_line, ignore_case, count
            )
        text = self.text_before_cursor

        flags = re.MULTILINE
        if ignore_case:
            flags |= re.IGNORECASE
        iterator = re_finditer(sub, text, flags)

        matches = list(reversed(list(iterator)))
        if len(matches) < count:
            return None

        return matches[count - 1].start(0) - len(text)
