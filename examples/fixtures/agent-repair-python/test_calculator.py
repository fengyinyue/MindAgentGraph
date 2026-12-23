import pytest

from calculator import total_price


@pytest.mark.parametrize(
    "price,quantity,discount,expected",
    [(100, 3, 0, 300), (100, 3, 25, 225), (999, 1, 50, 499),
     (150, 0, 50, 0), (150, 3, 100, 0), (0, 2, 15, 0)],
)
def test_price(price, quantity, discount, expected):
    assert total_price(price, quantity, discount) == expected


@pytest.mark.parametrize("args", [(-1, 1, 0), (100, -1, 0), (100, 1, -1), (100, 1, 101)])
def test_invalid_values(args):
    with pytest.raises(ValueError):
        total_price(*args)
