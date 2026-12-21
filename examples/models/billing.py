from shop.domain import Cents


def additional_charge(price: Cents, paid: Cents) -> Cents:
    return max(price - paid, 0)
