from dataclasses import dataclass
from typing import Annotated, Literal

from annotated_types import Ge, Le

type Cents = Annotated[int, Ge(0)]
type Count = Annotated[int, Ge(0)]
type Percent = Annotated[int, Ge(0), Le(100)]


@dataclass(frozen=True, slots=True)
class Line:
    price: Cents
    quantity: Count
    clearance: bool


@dataclass(frozen=True, slots=True)
class Coupon:
    kind: Literal["none", "percent", "free_item", "fixed"]
    percent: Percent
    amount: Cents


@dataclass(frozen=True, slots=True)
class Customer:
    vip: bool
    tax_exempt: bool
    points: Cents
    gift_balance: Cents


@dataclass(frozen=True, slots=True)
class Bill:
    subtotal: Cents
    discount: Cents
    shipping: Cents
    tax: Cents
    points_used: Cents
    gift_used: Cents
    charge: Cents
