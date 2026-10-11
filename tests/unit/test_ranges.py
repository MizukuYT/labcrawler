import pytest

from lc_common.ranges import IdRange, RangeError, parse_range, range_from_cli


@pytest.mark.parametrize(
    "text,expected",
    [
        ("[5,10]", (5, 10)),
        ("7", (0, 7)),
        ("[5,]", (5, None)),
        ("", (0, None)),
        (None, (0, None)),
        ("   ", (0, None)),
        (" [ 5 , ] ", (5, None)),
        ("0", (0, 0)),
        ("[3,3]", (3, 3)),
        ("[0,0]", (0, 0)),
        (" [ 1 , 2 ] ", (1, 2)),
        (str(2**63 - 1), (0, 2**63 - 1)),
    ],
)
def test_parse_valid(text, expected):
    r = parse_range(text)
    assert (r.start, r.end) == expected


@pytest.mark.parametrize(
    "text",
    ["[5,3]", "-1", "[-1,4]", "1e3", "abc", "[,5]", "[1,2,3]", "9223372036854775808",
     "[5,10", "5,10]", "[a,b]", "1.5", "٣", "[5;10]", "[]", "[,]"],
)
def test_parse_invalid(text):
    with pytest.raises(RangeError):
        parse_range(text)


def test_count_and_open():
    assert parse_range("[5,10]").count() == 6
    assert parse_range("[5,]").count() is None
    assert parse_range("[5,]").is_open
    assert not parse_range("[5,10]").is_open


def test_cli_variant():
    assert range_from_cli(None, None) == IdRange(0, None)
    assert range_from_cli(5, None) == IdRange(5, None)
    assert range_from_cli(None, 9) == IdRange(0, 9)
    assert range_from_cli(2, 9) == IdRange(2, 9)
    with pytest.raises(RangeError):
        range_from_cli(9, 5)
    with pytest.raises(RangeError):
        range_from_cli(-1, None)
    with pytest.raises(RangeError):
        range_from_cli(None, 2**63)
