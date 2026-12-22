from shop.domain import Bill, Coupon, Customer, Line


def checkout(cart: tuple[Line, ...], coupon: Coupon, customer: Customer, express: bool) -> Bill:
    subtotal = 0
    discount = 0
    free_used = False
    for line in cart:
        if line.quantity == 0:
            continue
        gross = line.price * line.quantity
        subtotal += gross
        if line.clearance:
            continue
        off = 0
        if line.quantity >= 10:
            off = gross * 10 // 100
        if coupon.kind == "percent":
            off += (gross - off) * coupon.percent // 100
        elif coupon.kind == "free_item" and not free_used:
            off = max(off, line.price)
            free_used = True
        elif coupon.kind == "fixed" and coupon.amount > discount:
            off += min(coupon.amount - discount, gross - off)
        discount += off

    if customer.vip and subtotal > 100_00:
        discount += (subtotal - discount) * 50 // 100
    net = subtotal - discount

    if net >= 50_00 or customer.vip:
        shipping = 15_00 if express else 0
    else:
        shipping = 25_00 if express else 7_00
    tax = 0 if customer.tax_exempt else (net + shipping) * 17 // 100
    left = net + shipping + tax

    points = 0
    if customer.points >= 5_00:
        points = min(customer.points, net // 2)
        left -= points

    gift = min(customer.gift_balance, left)
    if 0 < left - gift < 50:  # card processor minimum is 50 cents
        gift = max(0, left - 50)
    return Bill(subtotal, discount, shipping, tax, points, gift, left - gift)
