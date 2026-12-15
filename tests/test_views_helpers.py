"""The small, display-free parts of the popover controller."""

from typing import Any

import pytest

from ember_mug_app.views import _int_or_zero


@pytest.mark.parametrize(
    ("value", "expected"),
    [(640, 640), (640.7, 640), ("512.9", 512), (None, 0), ("", 0), ("tall", 0), ([], 0), (0, 0)],
)
def test_page_numbers_become_whole_numbers_or_zero(value: Any, expected: Any) -> None:
    assert _int_or_zero(value) == expected
