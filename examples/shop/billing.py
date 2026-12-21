from shop.domain import Cents


def additional_charge(price: Cents, paid: Cents) -> Cents:
    return price - paid if paid < price else 0
