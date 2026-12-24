"""Edit the checkout code as a developer would, and check the verdict."""

import pytest
from conftest import EXAMPLES, MakeModule, prove_alone
from models.checkout import bill, rules
from shop.checkout import checkout
from shop.domain import Coupon, Customer, Line

from pyfv import Status, prove

SOURCE = (EXAMPLES / "shop" / "checkout.py").read_text()

SKIP_EMPTY = "        if line.quantity == 0:\n            continue\n"
SKIP_CLEARANCE = "        if line.clearance:\n            continue\n"
TAX = "(net + shipping) * 17 // 100"
GIFT = """    gift = min(customer.gift_balance, left)
    if 0 < left - gift < 50:  # card processor minimum is 50 cents
        gift = max(0, left - 50)
"""
GIFT_REWRITTEN = """    gift = customer.gift_balance
    if gift >= left:
        gift = left
    elif left < 50:
        gift = 0
    elif left - gift < 50:
        gift = left - 50
"""


def edit(old: str, new: str) -> str:
    assert SOURCE.count(old) == 1
    return SOURCE.replace(old, new)


def test_original_is_proved() -> None:
    assert prove(checkout, bill, rules).ok


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(GIFT, GIFT_REWRITTEN, id="rewrite gift card logic"),
        pytest.param(TAX, "net * 17 // 100 + shipping * 17 // 100", id="split the tax"),
    ],
)
def test_correct_refactor_is_proved(make_module: MakeModule, old: str, new: str) -> None:
    assert prove(make_module(edit(old, new)).checkout, bill, rules).ok


@pytest.mark.parametrize(
    ("old", "new", "claim"),
    [
        pytest.param(
            "* 5 // 100", "* 50 // 100", "result.discount equals the model", id="vip discount"
        ),
        pytest.param(
            "max(0, left - 50)", "left - 50", "Bill is valid: gift_used", id="negative gift"
        ),
        pytest.param(
            SKIP_CLEARANCE, "", "each item: discount equals the model", id="no clearance rule"
        ),
        pytest.param(
            SKIP_EMPTY, "", "each item: discount equals the model", id="no quantity check"
        ),
        pytest.param(
            "subtotal = 0",
            "subtotal = 1",
            "before the loop: subtotal equals the model",
            id="bad start",
        ),
    ],
)
def test_wrong_edit_is_refuted(make_module: MakeModule, old: str, new: str, claim: str) -> None:
    report = prove(make_module(edit(old, new)).checkout, bill, rules)
    refuted = {c.name for c in report.failures if c.status is Status.REFUTED}
    assert claim in refuted


def test_negative_gift_card_happens_in_real_python(make_module: MakeModule) -> None:
    broken = make_module(edit("max(0, left - 50)", "left - 50")).checkout
    vip = Customer(vip=True, tax_exempt=True, points=0, gift_balance=0)
    order = (Line(price=30, quantity=1, clearance=False),), Coupon("none", 0, 0), vip, False
    assert broken(*order).gift_used == -20
    assert bill(*order).gift_used == 0


def test_model_rules_are_checked(make_module: MakeModule) -> None:
    source = (EXAMPLES / "models" / "checkout.py").read_text()
    changed = source.replace("return min(points, net // 2) if", "return net // 2 if")
    assert changed != source
    model = make_module(changed)
    report = prove_alone(model.bill, model.rules)
    assert "model rules" in {c.name for c in report.failures}
