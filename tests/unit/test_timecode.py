import pytest
from pydantic import ValidationError

from dehydrater.domain.timecode import Moment, format_moment, format_timecode


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "00:00"), (59.9, "00:59"), (754, "12:34"), (3600, "1:00:00"), (3725, "1:02:05")],
)
def test_format_timecode(seconds: float, expected: str) -> None:
    assert format_timecode(seconds) == expected


def test_format_moment_single_and_multi() -> None:
    m = Moment(recording=2, at=683)
    assert format_moment(m, multi=False) == "11:23"
    assert format_moment(m, multi=True) == "2 - 11:23"
    assert format_moment(Moment(recording=1, at=3725), multi=True) == "1 - 1:02:05"


def test_moment_ordering_and_validation() -> None:
    a = Moment(recording=1, at=3000)
    b = Moment(recording=2, at=10)
    c = Moment(recording=2, at=20)
    assert a < b < c
    assert min([c, b, a]) == a
    with pytest.raises(ValidationError):
        Moment(recording=0, at=1.0)
