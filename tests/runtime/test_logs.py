import logging

import pytest

from runtime.logs import _Formatter


def test_a_log_shows_where_it_went_wrong_but_not_what_the_error_says(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def ask() -> None:
        try:
            raise ValueError("Ann Example, account 12345678")
        except ValueError as error:
            raise RuntimeError("bad answer about Ann Example") from error

    try:
        ask()
    except RuntimeError:
        logging.getLogger("test").exception("case %s failed", "c1")

    text = _Formatter("%(message)s").format(caplog.records[-1])
    assert text.startswith("case c1 failed")
    assert "in ask" in text and "caused by" in text
    assert "ValueError" in text and "RuntimeError" in text
    # Only the line of code that quotes it, and never a value.
    assert "12345678" not in text.replace('raise ValueError("Ann Example, account 12345678")', "")
