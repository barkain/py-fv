# Examples

This directory is a small project with two cases:

| Case | Production code | Model |
| --- | --- | --- |
| `billing` | [`shop/billing.py`](shop/billing.py) | [`models/billing.py`](models/billing.py) |
| `checkout` | [`shop/checkout.py`](shop/checkout.py) | [`models/checkout.py`](models/checkout.py) |

- [`shop/domain.py`](shop/domain.py) contains the data types. The code and the models use the same types.
- [`pyproject.toml`](pyproject.toml) connects each function to its model.

Do all commands on this page from the root directory of the repository.

## The checkout case

The function calculates the bill for a cart. It applies these rules:

- A line of 10 items or more gets a 10% discount.
- One coupon applies: a percentage, a free item, or a fixed amount.
- Clearance items get no discount from these two rules.
- A VIP customer gets 5% off if the subtotal is more than $100.
- Shipping is less expensive for a VIP customer, and for an order of $50 or more.
- Tax is 17%, unless the customer is tax-exempt.
- The customer can pay a part with points and with a gift card.
- If a gift card cannot pay the full amount, a minimum of 50 cents stays for the card payment. If the amount is less than 50 cents, the customer pays it all by card.

**The production code** puts all rules in one function. It has a loop, a flag, and many `if` statements.

**The model** has one small function for each rule. For example:

```python
def vip_discount(net: Cents, subtotal: Cents, vip: bool) -> Cents:
    return net * 5 // 100 if vip and subtotal > 100_00 else 0
```

The model also has a function with the name `rules`. It contains facts that must be true for each bill. For example, the discount is never more than the subtotal. py-fv proves these facts too.

## Run the check

```bash
uv run pyfv examples
```

The result is:

```
checkout: PROVED (116/116 goals)
billing: PROVED (3/3 goals)
```

This proof is for all prices, all quantities, and carts of all lengths.

## Try some changes

Make each change in `examples/shop/checkout.py`. Run the check again. Then undo the change:

```bash
git restore examples/shop/checkout.py
```

### 1. Change a business rule

Change `* 5 // 100` to `* 50 // 100`.

```
checkout: FAILED (115/116 goals)
  refuted: result.discount equals the model (z3: refuted, cvc5: refuted)
```

The VIP discount in the code is not the same as in the model.

### 2. Add an error that is difficult to find

Change `max(0, left - 50)` to `left - 50`.

```
checkout: FAILED (111/116 goals)
  refuted: Bill is valid: gift_used [checkout.py:46] (z3: refuted, cvc5: refuted)
```

The value of `gift_used` can now be negative. For example, a tax-exempt VIP customer buys one item for 30 cents and has no gift card. The code charges 50 cents.

### 3. Improve the code

Change `(net + shipping) * 17 // 100` to `net * 17 // 100 + shipping * 17 // 100`.

```
checkout: PROVED (116/116 goals)
```

This change looks dangerous, because it rounds two times. But each shipping price is a full number of dollars, so the tax on shipping has no fraction. The result is always the same.

### 4. Use Python that is not supported

Change `discount += off` to `discount += round(off)`.

```
checkout: NOT TRANSLATABLE
  checkout.py:25: `round(off)`: this call is not supported
```

py-fv does not know the meaning of `round`. It does not guess, and the check fails.

## How to read a failure

A failure has these parts:

```
  refuted: result.discount equals the model (z3: refuted, cvc5: refuted)
    coupon.amount=0, coupon.kind="none", ..., total t.discount=9899, total t.subtotal=10001
```

- `result.discount` is the field that is not correct.
- `z3` and `cvc5` are the answers of the two solvers.
- The second line gives values that cause the failure. The values can be different on your computer.
- A name that starts with `total` is a value from the loop, not an input. In this example, the discount is 9899 and the subtotal is 10001 after the loop.

Correct the first failure first. The other goals can depend on it.
