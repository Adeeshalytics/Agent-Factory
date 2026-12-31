"""Logs without the data of a case.

The text of an error may quote a customer. So a log shows what kind of error it was and where it
happened, but not what it says.
"""

import logging
import traceback
from types import TracebackType


class _Formatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Another handler may have left the usual text here.
        record.exc_text = None
        text = super().format(record)
        record.exc_text = None
        return text

    def formatException(  # noqa: N802
        self,
        ei: tuple[type[BaseException], BaseException, TracebackType | None]
        | tuple[None, None, None],
    ) -> str:
        parts, error, seen = [], ei[1], set[int]()
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            where = "".join(traceback.format_tb(error.__traceback__))
            parts.append(f"{where}{type(error).__name__}")
            hidden = error.__suppress_context__
            error = error.__cause__ or (None if hidden else error.__context__)
        return "\n\ncaused by\n".join(parts)


def set_up() -> None:
    """For everything that this process writes. Uvicorn has to be started with log_config=None."""
    handler = logging.StreamHandler()
    handler.setFormatter(_Formatter("%(levelname)s:%(name)s:%(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # Writes the address of every request, which can hold the id of a customer.
    logging.getLogger("httpx").setLevel(logging.WARNING)
