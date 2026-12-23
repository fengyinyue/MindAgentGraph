"""Small intentionally buggy fixture for the MAG Agent repair workflow."""


def total_price(unit_price_cents: int, quantity: int, discount_percent: int = 0) -> int:
    """Total in cents, integer arithmetic, round down fractional cents.

    Unit price and quantity must be nonnegative; discount is an integer 0..100.
    """
    # INTENTIONAL BUGS: discount applied per unit incorrectly, no validation.
    return unit_price_cents * quantity - discount_percent
