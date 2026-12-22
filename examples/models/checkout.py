from dataclasses import dataclass

from shop.domain import Bill, Cents, Coupon, Customer, Line


@dataclass(frozen=True, slots=True)
class Totals:
    subtotal: Cents
    discount: Cents
    free_used: bool

    def __post_init__(self) -> None:
        assert self.discount <= self.subtotal


def line_discount(line: Line, coupon: Coupon, given: Cents, free_used: bool) -> Cents:
    if line.quantity == 0 or line.clearance:
        return 0
    gross = line.price * line.quantity
    bulk = gross * 10 // 100 if line.quantity >= 10 else 0
    if coupon.kind == "percent":
        return bulk + (gross - bulk) * coupon.percent // 100
    if coupon.kind == "free_item" and not free_used:
        return max(bulk, line.price)
    if coupon.kind == "fixed":
        return bulk + min(max(coupon.amount - given, 0), gross - bulk)
    return bulk


def add_line(t: Totals, line: Line, coupon: Coupon) -> Totals:
    uses_free_item = coupon.kind == "free_item" and line.quantity > 0 and not line.clearance
    return Totals(
        subtotal=t.subtotal + line.price * line.quantity,
        discount=t.discount + line_discount(line, coupon, t.discount, t.free_used),
        free_used=t.free_used or uses_free_item,
    )


def vip_discount(net: Cents, subtotal: Cents, vip: bool) -> Cents:
    return net * 50 // 100 if vip and subtotal > 100_00 else 0


def shipping_fee(net: Cents, vip: bool, express: bool) -> Cents:
    reduced = vip or net >= 50_00
    if express:
        return 15_00 if reduced else 25_00
    return 0 if reduced else 7_00


def points_used(net: Cents, points: Cents) -> Cents:
    return min(points, net // 2) if points >= 5_00 else 0


def gift_used(left: Cents, balance: Cents) -> Cents:
    if balance >= left:
        return left
    return min(balance, max(0, left - 50))  # leave at least 50 cents for the card


def bill(cart: tuple[Line, ...], coupon: Coupon, customer: Customer, express: bool) -> Bill:
    t = Totals(0, 0, False)
    for line in cart:
        t = add_line(t, line, coupon)
    before_vip = t.subtotal - t.discount
    vip = vip_discount(before_vip, t.subtotal, customer.vip)
    net = before_vip - vip
    shipping = shipping_fee(net, customer.vip, express)
    tax = 0 if customer.tax_exempt else (net + shipping) * 17 // 100
    points = points_used(net, customer.points)
    left = net + shipping + tax - points
    gift = gift_used(left, customer.gift_balance)
    return Bill(t.subtotal, t.discount + vip, shipping, tax, points, gift, left - gift)


def rules(b: Bill, customer: Customer) -> bool:
    return (
        b.discount <= b.subtotal
        and b.points_used <= customer.points
        and b.gift_used <= customer.gift_balance
        and b.charge + b.gift_used + b.points_used == b.subtotal - b.discount + b.shipping + b.tax
    )
